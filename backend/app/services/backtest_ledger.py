"""Read-only, FIFO-matched ledger and daily P&L attribution for saved backtests.

The persisted Trade rows are the authoritative execution fills. Detailed fee fields
are enriched from the immutable backtest metrics JSON when available; older runs
remain readable using the total transaction_cost column alone.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Mapping

import sqlalchemy as sa
from app.db.session import session_scope
from app.models.backtest import Backtest
from app.models.portfolio_snapshot import PortfolioSnapshot
from app.models.stock import Stock
from app.models.trade import Trade
from sqlalchemy.orm import Session

ZERO = Decimal("0")
CENT = Decimal("0.01")
RECONCILIATION_TOLERANCE = Decimal("0.05")


def _decimal(value: Any, default: Decimal = ZERO) -> Decimal:
    if value is None or isinstance(value, bool):
        return default
    try:
        return Decimal(str(value))
    except (ValueError, TypeError, ArithmeticError):
        return default


def _float(value: Decimal, places: int = 4) -> float:
    return float(round(value, places))


def _timestamp_key(value: Any) -> str:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None).isoformat(timespec="seconds")
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=None).isoformat(timespec="seconds")
        except ValueError:
            return value
    return str(value or "")


def _trade_key(trade: Mapping[str, Any]) -> tuple[str, str, int, Decimal, str]:
    quantity = int(_decimal(trade.get("quantity")))
    price = _decimal(trade.get("price")).quantize(Decimal("0.0001"))
    return (
        str(trade.get("symbol", "")).upper(),
        str(trade.get("action", "")).upper(),
        quantity,
        price,
        _timestamp_key(trade.get("timestamp")),
    )


def _trade_shape_key(trade: Mapping[str, Any]) -> tuple[str, str, int]:
    return (
        str(trade.get("symbol", "")).upper(),
        str(trade.get("action", "")).upper(),
        int(_decimal(trade.get("quantity"))),
    )


def _normalize_fills(
    database_rows: list[tuple[Trade, str]],
    saved_metrics: Mapping[str, Any],
) -> list[dict[str, Any]]:
    saved_rows = saved_metrics.get("trades")
    if not isinstance(saved_rows, list):
        nested = saved_metrics.get("metrics")
        saved_rows = nested.get("trades", []) if isinstance(nested, dict) else []

    exact_queues: dict[tuple[str, str, int, Decimal, str], deque[dict[str, Any]]] = (
        defaultdict(deque)
    )
    shape_queues: dict[tuple[str, str, int], deque[dict[str, Any]]] = defaultdict(deque)
    for item in saved_rows:
        if isinstance(item, dict):
            exact_queues[_trade_key(item)].append(item)
            shape_queues[_trade_shape_key(item)].append(item)

    fills: list[dict[str, Any]] = []
    for row, symbol in database_rows:
        row_identity = {
            "symbol": symbol,
            "action": row.action,
            "quantity": row.quantity,
            "price": row.price,
            "timestamp": row.timestamp,
        }
        exact_key = _trade_key(row_identity)
        shape_key = _trade_shape_key(row_identity)
        exact_queue = exact_queues[exact_key]
        shape_queue = shape_queues[shape_key]
        details: dict[str, Any] = {}
        if exact_queue:
            details = exact_queue.popleft()
            # Remove the same metadata record from the chronological fallback queue.
            for index, candidate in enumerate(shape_queue):
                if candidate is details:
                    del shape_queue[index]
                    break
        elif shape_queue:
            # Legacy databases can normalize timestamps differently; rows and saved
            # metadata are both ordered by execution time, then insertion sequence.
            details = shape_queue.popleft()
        quantity = int(row.quantity)
        price = _decimal(row.price)
        # Keep the higher-precision immutable execution record when present;
        # the Numeric(18, 4) column is a compatibility copy for older consumers.
        transaction_cost = (
            _decimal(details.get("transaction_cost"))
            if details.get("transaction_cost") is not None
            else _decimal(row.transaction_cost)
        )
        notional = price * quantity
        fill_rate = (
            _decimal(details.get("fill_rate"))
            if details.get("fill_rate") is not None
            else _decimal(row.fill_rate, Decimal("1"))
        )
        fills.append(
            {
                "fill_id": int(row.id),
                "symbol": str(symbol).upper(),
                "action": str(row.action).upper(),
                "quantity": quantity,
                "price": _float(price),
                "timestamp": _timestamp_key(row.timestamp),
                "gross_notional": _float(notional),
                "transaction_cost": _float(transaction_cost, 8),
                "broker_commission": (
                    _float(_decimal(details["broker_commission"]), 8)
                    if details.get("broker_commission") is not None
                    else None
                ),
                "sebon_fee": (
                    _float(_decimal(details["sebon_fee"]), 8)
                    if details.get("sebon_fee") is not None
                    else None
                ),
                "dp_charge": (
                    _float(_decimal(details["dp_charge"]), 8)
                    if details.get("dp_charge") is not None
                    else None
                ),
                "fee_model_version": details.get("fee_model_version"),
                "fill_rate": _float(fill_rate, 6),
                "cash_flow": _float(
                    (
                        -notional - transaction_cost
                        if str(row.action).upper() == "BUY"
                        else notional - transaction_cost
                    ),
                    8,
                ),
            }
        )
    return sorted(fills, key=lambda item: (item["timestamp"], item["fill_id"]))


def _apply_fill(
    inventory: dict[str, deque[dict[str, Any]]],
    fill: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Apply one persisted fill to FIFO inventory and return any closed lot slices."""
    symbol = str(fill["symbol"]).upper()
    action = str(fill["action"]).upper()
    quantity = _decimal(fill.get("quantity"))
    price = _decimal(fill.get("price"))
    fee = _decimal(fill.get("transaction_cost"))
    if quantity <= 0 or price <= 0:
        return []

    lots = inventory[symbol]
    if action == "BUY":
        lots.append(
            {
                "entry_fill_id": int(fill["fill_id"]),
                "symbol": symbol,
                "entry_timestamp": str(fill["timestamp"]),
                "entry_date": str(fill["timestamp"])[:10],
                "entry_price": price,
                "original_quantity": quantity,
                "quantity_remaining": quantity,
                "entry_fee_per_share": fee / quantity,
                "entry_fee_remaining": fee,
            }
        )
        return []
    if action != "SELL":
        return []

    remaining = quantity
    exit_fee_per_share = fee / quantity
    closed: list[dict[str, Any]] = []
    while remaining > 0 and lots:
        lot = lots[0]
        matched = min(remaining, _decimal(lot["quantity_remaining"]))
        entry_price = _decimal(lot["entry_price"])
        entry_fee = _decimal(lot["entry_fee_per_share"]) * matched
        exit_fee = exit_fee_per_share * matched
        gross_pnl = (price - entry_price) * matched
        net_pnl = gross_pnl - entry_fee - exit_fee
        entry_notional = entry_price * matched
        return_denominator = entry_notional + entry_fee
        closed.append(
            {
                "symbol": symbol,
                "entry_fill_id": lot["entry_fill_id"],
                "exit_fill_id": int(fill["fill_id"]),
                "entry_timestamp": lot["entry_timestamp"],
                "exit_timestamp": str(fill["timestamp"]),
                "entry_date": lot["entry_date"],
                "exit_date": str(fill["timestamp"])[:10],
                "quantity": _float(matched, 4),
                "entry_price": _float(entry_price),
                "exit_price": _float(price),
                "entry_notional": _float(entry_notional),
                "exit_notional": _float(price * matched),
                "gross_pnl": _float(gross_pnl),
                "entry_fee": _float(entry_fee, 8),
                "exit_fee": _float(exit_fee, 8),
                "total_fees": _float(entry_fee + exit_fee, 8),
                "net_pnl": _float(net_pnl),
                "gross_return_pct": (
                    _float(gross_pnl / entry_notional, 6)
                    if entry_notional > 0
                    else None
                ),
                "net_return_pct": (
                    _float(net_pnl / return_denominator, 6)
                    if return_denominator > 0
                    else None
                ),
                "result": "WIN" if net_pnl > 0 else "LOSS" if net_pnl < 0 else "FLAT",
            }
        )
        lot["quantity_remaining"] = _decimal(lot["quantity_remaining"]) - matched
        lot["entry_fee_remaining"] = (
            _decimal(lot["entry_fee_remaining"]) - entry_fee
        )
        remaining -= matched
        if _decimal(lot["quantity_remaining"]) <= 0:
            lots.popleft()
    return closed


def _snapshot_dict(snapshot: Any) -> dict[str, Any]:
    positions = snapshot.positions if isinstance(snapshot.positions, dict) else {}
    return {
        "date": snapshot.date.isoformat(),
        "equity": _float(_decimal(snapshot.equity)),
        "cash": _float(_decimal(snapshot.cash)),
        "positions_value": _float(_decimal(snapshot.equity) - _decimal(snapshot.cash)),
        "positions": positions,
    }


def _mark_inventory(
    inventory: Mapping[str, deque[dict[str, Any]]],
    positions: Mapping[str, Any],
) -> tuple[Decimal, Decimal, Decimal, list[dict[str, Any]]]:
    gross_unrealized = ZERO
    remaining_entry_fees = ZERO
    market_value = ZERO
    open_lots: list[dict[str, Any]] = []
    for symbol in sorted(inventory):
        position = positions.get(symbol, {})
        position_data = position if isinstance(position, dict) else {}
        mark_price = _decimal(position_data.get("mark_price"))
        for lot in inventory[symbol]:
            quantity = _decimal(lot["quantity_remaining"])
            entry_price = _decimal(lot["entry_price"])
            if mark_price <= 0:
                mark = entry_price
            else:
                mark = mark_price
            entry_fee_remaining = _decimal(lot["entry_fee_remaining"])
            gross = (mark - entry_price) * quantity
            gross_unrealized += gross
            remaining_entry_fees += entry_fee_remaining
            market_value += mark * quantity
            open_lots.append(
                {
                    "symbol": symbol,
                    "entry_fill_id": lot["entry_fill_id"],
                    "entry_timestamp": lot["entry_timestamp"],
                    "entry_date": lot["entry_date"],
                    "quantity_remaining": _float(quantity, 4),
                    "entry_price": _float(entry_price),
                    "mark_price": _float(mark),
                    "market_value": _float(mark * quantity),
                    "entry_fee_remaining": _float(entry_fee_remaining, 8),
                    "unrealized_gross_pnl": _float(gross),
                    "unrealized_net_pnl": _float(gross - entry_fee_remaining),
                }
            )
    return (
        gross_unrealized,
        remaining_entry_fees,
        market_value,
        open_lots,
    )


def build_backtest_ledger(
    *,
    backtest_id: int,
    strategy_id: int,
    config: Mapping[str, Any],
    saved_metrics: Mapping[str, Any],
    created_at: str | None,
    fills: list[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    limit: int = 500,
    offset: int = 0,
    snapshot_limit: int = 500,
) -> dict[str, Any]:
    """Build closed/open FIFO lots and reconcile daily P&L to saved equity snapshots."""
    inventory: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    closed_lots: list[dict[str, Any]] = []
    unmatched_sells: list[dict[str, Any]] = []
    realized_by_date: dict[str, Decimal] = defaultdict(lambda: ZERO)
    symbol_stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "symbol": "",
            "closed_lots": 0,
            "closed_quantity": ZERO,
            "gross_pnl": ZERO,
            "fees": ZERO,
            "net_pnl": ZERO,
            "wins": 0,
            "losses": 0,
        }
    )

    buy_fees = ZERO
    sell_fees = ZERO
    total_notional = ZERO
    for fill in fills:
        quantity = _decimal(fill.get("quantity"))
        notional = _decimal(fill.get("gross_notional"))
        fee = _decimal(fill.get("transaction_cost"))
        total_notional += notional
        if str(fill.get("action", "")).upper() == "BUY":
            buy_fees += fee
        elif str(fill.get("action", "")).upper() == "SELL":
            sell_fees += fee
        matches = _apply_fill(inventory, fill)
        for closed in matches:
            closed_lots.append(closed)
            exit_date = str(closed["exit_date"])
            net_pnl = _decimal(closed["net_pnl"])
            realized_by_date[exit_date] += net_pnl
            stats = symbol_stats[str(closed["symbol"])]
            stats["symbol"] = str(closed["symbol"])
            stats["closed_lots"] += 1
            stats["closed_quantity"] += _decimal(closed["quantity"])
            stats["gross_pnl"] += _decimal(closed["gross_pnl"])
            stats["fees"] += _decimal(closed["total_fees"])
            stats["net_pnl"] += net_pnl
            stats["wins"] += 1 if net_pnl > 0 else 0
            stats["losses"] += 1 if net_pnl < 0 else 0

        if str(fill.get("action", "")).upper() == "SELL":
            matched_quantity = sum(
                (_decimal(item["quantity"]) for item in matches), ZERO
            )
            unmatched_quantity = quantity - matched_quantity
            if unmatched_quantity > 0:
                unmatched_sells.append(
                    {
                        "fill_id": fill["fill_id"],
                        "symbol": fill["symbol"],
                        "timestamp": fill["timestamp"],
                        "unmatched_quantity": _float(unmatched_quantity, 4),
                    }
                )

    normalized_snapshots = sorted(snapshots, key=lambda item: item["date"])
    daily_attribution: list[dict[str, Any]] = []
    replay_inventory: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    fill_cursor = 0
    previous_unrealized_net = ZERO
    initial_equity = _decimal(
        saved_metrics.get(
            "initial_equity",
            config.get("initial_capital", 0),
        )
    )
    previous_equity = initial_equity
    if previous_equity <= 0 and normalized_snapshots:
        previous_equity = _decimal(normalized_snapshots[0]["equity"])

    for snapshot in normalized_snapshots:
        snapshot_date = str(snapshot["date"])
        while (
            fill_cursor < len(fills)
            and str(fills[fill_cursor]["timestamp"])[:10] <= snapshot_date
        ):
            _apply_fill(replay_inventory, fills[fill_cursor])
            fill_cursor += 1

        positions = snapshot.get("positions", {})
        positions_map = positions if isinstance(positions, dict) else {}
        gross_unrealized, entry_fees_remaining, _, _ = _mark_inventory(
            replay_inventory,
            positions_map,
        )
        current_unrealized_net = gross_unrealized - entry_fees_remaining
        realized_today = realized_by_date.get(snapshot_date, ZERO)
        unrealized_change = current_unrealized_net - previous_unrealized_net
        attributed_net_pnl = realized_today + unrealized_change
        equity = _decimal(snapshot.get("equity"))
        cash = _decimal(snapshot.get("cash"))
        positions_value = _decimal(snapshot.get("positions_value"))
        if positions_value == 0 and positions_map:
            positions_value = sum(
                (
                    _decimal(item.get("market_value"))
                    for item in positions_map.values()
                    if isinstance(item, dict)
                ),
                ZERO,
            )
        equity_change = equity - previous_equity
        reconciliation_difference = equity_change - attributed_net_pnl
        denominator = previous_equity if previous_equity > 0 else ZERO
        daily_attribution.append(
            {
                "date": snapshot_date,
                "equity": _float(equity),
                "cash": _float(cash),
                "positions_value": _float(positions_value),
                "cash_pct": _float(cash / equity, 6) if equity > 0 else None,
                "invested_pct": (
                    _float(positions_value / equity, 6) if equity > 0 else None
                ),
                "realized_net_pnl": _float(realized_today),
                "unrealized_net_pnl": _float(current_unrealized_net),
                "unrealized_change_net_pnl": _float(unrealized_change),
                "attributed_net_pnl": _float(attributed_net_pnl),
                "equity_change": _float(equity_change),
                "reconciliation_difference": _float(reconciliation_difference),
                "daily_return_pct": (
                    _float(attributed_net_pnl / denominator, 6)
                    if denominator > 0
                    else None
                ),
                "equity_return_pct": (
                    _float(equity_change / denominator, 6)
                    if denominator > 0
                    else None
                ),
                "reconciliation_status": (
                    "balanced"
                    if abs(reconciliation_difference) <= RECONCILIATION_TOLERANCE
                    else "review"
                ),
            }
        )
        previous_equity = equity
        previous_unrealized_net = current_unrealized_net

    latest_snapshot = normalized_snapshots[-1] if normalized_snapshots else {}
    latest_positions = latest_snapshot.get("positions", {})
    latest_positions_map = (
        latest_positions if isinstance(latest_positions, dict) else {}
    )
    gross_unrealized, remaining_entry_fees, open_market_value, open_lots = (
        _mark_inventory(inventory, latest_positions_map)
    )
    latest_date = str(latest_snapshot.get("date", "")) or None
    for item in open_lots:
        item["mark_date"] = latest_date

    realized_gross = sum(
        (_decimal(item["gross_pnl"]) for item in closed_lots), ZERO
    )
    realized_net = sum((_decimal(item["net_pnl"]) for item in closed_lots), ZERO)
    realized_fees = sum(
        (_decimal(item["total_fees"]) for item in closed_lots), ZERO
    )
    wins = [item for item in closed_lots if _decimal(item["net_pnl"]) > 0]
    losses = [item for item in closed_lots if _decimal(item["net_pnl"]) < 0]
    gross_profit = sum((_decimal(item["net_pnl"]) for item in wins), ZERO)
    gross_loss = abs(sum((_decimal(item["net_pnl"]) for item in losses), ZERO))
    win_rate = Decimal(len(wins)) / Decimal(len(closed_lots)) if closed_lots else ZERO
    profit_factor = (
        gross_profit / gross_loss if gross_loss > 0 else None
    )
    expectancy = realized_net / Decimal(len(closed_lots)) if closed_lots else ZERO

    for symbol, lots in inventory.items():
        stats = symbol_stats[symbol]
        stats["symbol"] = symbol
        stats["open_quantity"] = sum(
            (_decimal(item["quantity_remaining"]) for item in lots), ZERO
        )
    for open_lot in open_lots:
        stats = symbol_stats[str(open_lot["symbol"])]
        stats["unrealized_net_pnl"] = (
            _decimal(stats.get("unrealized_net_pnl"))
            + _decimal(open_lot["unrealized_net_pnl"])
        )
        stats["remaining_entry_fees"] = (
            _decimal(stats.get("remaining_entry_fees"))
            + _decimal(open_lot["entry_fee_remaining"])
        )

    symbol_attribution: list[dict[str, Any]] = []
    for symbol in sorted(symbol_stats):
        stats = symbol_stats[symbol]
        closed_count = int(stats["closed_lots"])
        symbol_attribution.append(
            {
                "symbol": symbol,
                "closed_lots": closed_count,
                "closed_quantity": _float(_decimal(stats["closed_quantity"]), 4),
                "gross_realized_pnl": _float(_decimal(stats["gross_pnl"])),
                "realized_fees": _float(_decimal(stats["fees"]), 8),
                "realized_net_pnl": _float(_decimal(stats["net_pnl"])),
                "winning_lots": int(stats["wins"]),
                "losing_lots": int(stats["losses"]),
                "open_quantity": _float(_decimal(stats.get("open_quantity")), 4),
                "unrealized_net_pnl": _float(
                    _decimal(stats.get("unrealized_net_pnl"))
                ),
                "remaining_entry_fees": _float(
                    _decimal(stats.get("remaining_entry_fees")), 8
                ),
            }
        )
    symbol_attribution.sort(
        key=lambda item: (item["realized_net_pnl"], item["symbol"]),
        reverse=True,
    )

    metrics_payload = saved_metrics.get("metrics")
    metric_values = (
        metrics_payload if isinstance(metrics_payload, dict) else saved_metrics
    )
    final_equity = _decimal(
        metric_values.get(
            "final_equity",
            latest_snapshot.get("equity", initial_equity),
        )
    )
    summary = {
        "initial_equity": _float(initial_equity),
        "final_equity": _float(final_equity),
        "net_profit": _float(final_equity - initial_equity),
        "total_return": _float(_decimal(metric_values.get("total_return")), 6),
        "annualized_return": _float(
            _decimal(metric_values.get("annualized_return")), 6
        ),
        "max_drawdown": _float(_decimal(metric_values.get("max_drawdown")), 6),
        "sharpe_ratio": metric_values.get("sharpe_ratio"),
        "sortino_ratio": metric_values.get("sortino_ratio"),
        "profit_factor": (
            _float(profit_factor, 4) if profit_factor is not None else None
        ),
        "trade_fills": len(fills),
        "buy_fills": sum(1 for item in fills if item["action"] == "BUY"),
        "sell_fills": sum(1 for item in fills if item["action"] == "SELL"),
        "closed_lots": len(closed_lots),
        "open_lots": len(open_lots),
        "winning_lots": len(wins),
        "losing_lots": len(losses),
        "win_rate": _float(win_rate, 6),
        "expectancy": _float(expectancy),
        "realized_gross_pnl": _float(realized_gross),
        "realized_net_pnl": _float(realized_net),
        "realized_fees": _float(realized_fees, 8),
        "unrealized_gross_pnl": _float(gross_unrealized),
        "unrealized_net_pnl": _float(gross_unrealized - remaining_entry_fees),
        "remaining_entry_fees": _float(remaining_entry_fees, 8),
        "buy_fees": _float(buy_fees, 8),
        "sell_fees": _float(sell_fees, 8),
        "total_transaction_costs": _float(buy_fees + sell_fees, 8),
        "total_traded_notional": _float(total_notional),
        "turnover_ratio": _float(
            _decimal(metric_values.get("turnover_ratio")), 6
        ),
        "open_market_value": _float(open_market_value),
        "unmatched_sell_quantity": _float(
            sum(
                (_decimal(item["unmatched_quantity"]) for item in unmatched_sells),
                ZERO,
            ),
            4,
        ),
        "observed_sessions": len(normalized_snapshots),
        "latest_snapshot_date": latest_date,
        "fee_model_version": (
            saved_metrics.get("config", {}).get("fee_model_version")
            if isinstance(saved_metrics.get("config"), dict)
            else None
        ),
        "capital_gains_tax_included": False,
    }

    page_end = offset + limit
    selected_daily = (
        daily_attribution[-snapshot_limit:]
        if len(daily_attribution) > snapshot_limit
        else daily_attribution
    )
    return {
        "backtest_id": backtest_id,
        "strategy_id": strategy_id,
        "created_at": created_at,
        "config": dict(config),
        "summary": summary,
        "fills": fills[offset:page_end],
        "fills_total": len(fills),
        "closed_lots": closed_lots[offset:page_end],
        "closed_lots_total": len(closed_lots),
        "open_lots": open_lots,
        "symbol_attribution": symbol_attribution,
        "daily_attribution": selected_daily,
        "daily_attribution_total": len(daily_attribution),
        "unmatched_sells": unmatched_sells,
        "pagination": {
            "limit": limit,
            "offset": offset,
            "has_more_fills": page_end < len(fills),
            "has_more_closed_lots": page_end < len(closed_lots),
            "snapshot_limit": snapshot_limit,
            "daily_attribution_truncated": len(daily_attribution) > snapshot_limit,
        },
    }


class BacktestLedgerService:
    """Read saved execution fills and snapshots into a reconciled FIFO ledger."""

    def __init__(self, session: Session | None = None) -> None:
        self._session = session

    def get_ledger(
        self,
        backtest_id: int,
        *,
        limit: int = 500,
        offset: int = 0,
        snapshot_limit: int = 500,
    ) -> dict[str, Any] | None:
        with session_scope(self._session) as session:
            backtest = session.get(Backtest, backtest_id)
            if backtest is None:
                return None
            rows = session.execute(
                sa.select(Trade, Stock.symbol)
                .join(Stock, Stock.id == Trade.stock_id)
                .where(Trade.backtest_id == backtest_id)
                .order_by(Trade.timestamp.asc(), Trade.id.asc())
            ).all()
            typed_rows: list[tuple[Trade, str]] = [
                (row[0], row[1]) for row in rows
            ]
            fills = _normalize_fills(typed_rows, backtest.metrics or {})
            snapshot_rows = session.scalars(
                sa.select(PortfolioSnapshot)
                .where(PortfolioSnapshot.backtest_id == backtest_id)
                .order_by(PortfolioSnapshot.date.asc(), PortfolioSnapshot.id.asc())
            ).all()
            snapshots = [_snapshot_dict(item) for item in snapshot_rows]
            if not snapshots:
                raw_curve = (backtest.metrics or {}).get("equity_curve", [])
                if isinstance(raw_curve, list):
                    snapshots = [
                        {
                            "date": str(item.get("date", "")),
                            "equity": _float(_decimal(item.get("equity"))),
                            "cash": _float(_decimal(item.get("cash"))),
                            "positions_value": _float(
                                _decimal(item.get("positions_value"))
                            ),
                            "positions": item.get("positions", {}),
                        }
                        for item in raw_curve
                        if isinstance(item, dict) and item.get("date")
                    ]
            return build_backtest_ledger(
                backtest_id=backtest.id,
                strategy_id=backtest.strategy_id,
                config=backtest.config or {},
                saved_metrics=backtest.metrics or {},
                created_at=(
                    backtest.created_at.isoformat()
                    if backtest.created_at
                    else None
                ),
                fills=fills,
                snapshots=snapshots,
                limit=limit,
                offset=offset,
                snapshot_limit=snapshot_limit,
            )
