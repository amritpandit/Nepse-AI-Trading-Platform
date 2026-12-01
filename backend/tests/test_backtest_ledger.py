"""Tests for saved backtest FIFO ledgers and daily portfolio P&L reconciliation."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from app.models.backtest import Backtest
from app.models.portfolio_snapshot import PortfolioSnapshot
from app.models.stock import Stock
from app.models.strategy import Strategy
from app.models.trade import Trade
from app.services.backtest_ledger import build_backtest_ledger
from sqlalchemy.orm import Session


def _fill(
    fill_id: int,
    action: str,
    quantity: int,
    price: float,
    timestamp: str,
    fee: float,
) -> dict:
    return {
        "fill_id": fill_id,
        "symbol": "NABIL",
        "action": action,
        "quantity": quantity,
        "price": price,
        "timestamp": timestamp,
        "gross_notional": quantity * price,
        "transaction_cost": fee,
        "fill_rate": 1.0,
    }


def _snapshot(
    day: str,
    equity: float,
    cash: float,
    positions: dict,
) -> dict:
    positions_value = equity - cash
    return {
        "date": day,
        "equity": equity,
        "cash": cash,
        "positions_value": positions_value,
        "positions": positions,
    }


def test_fifo_ledger_matches_partial_exit_and_reconciles_daily_pnl() -> None:
    fills = [
        _fill(1, "BUY", 10, 100.0, "2024-01-02T09:00:00", 10.0),
        _fill(2, "SELL", 5, 110.0, "2024-01-03T09:00:00", 5.0),
    ]
    snapshots = [
        _snapshot("2024-01-01", 10000.0, 10000.0, {}),
        _snapshot(
            "2024-01-02",
            10040.0,
            8990.0,
            {
                "NABIL": {
                    "quantity": 10,
                    "entry_price": 100.0,
                    "mark_price": 105.0,
                    "market_value": 1050.0,
                    "unrealized_pnl": 50.0,
                    "entry_date": "2024-01-02",
                }
            },
        ),
        _snapshot(
            "2024-01-03",
            10085.0,
            9535.0,
            {
                "NABIL": {
                    "quantity": 5,
                    "entry_price": 100.0,
                    "mark_price": 110.0,
                    "market_value": 550.0,
                    "unrealized_pnl": 50.0,
                    "entry_date": "2024-01-02",
                }
            },
        ),
        _snapshot(
            "2024-01-04",
            10075.0,
            9535.0,
            {
                "NABIL": {
                    "quantity": 5,
                    "entry_price": 100.0,
                    "mark_price": 108.0,
                    "market_value": 540.0,
                    "unrealized_pnl": 40.0,
                    "entry_date": "2024-01-02",
                }
            },
        ),
    ]

    ledger = build_backtest_ledger(
        backtest_id=8,
        strategy_id=3,
        config={"initial_capital": 10000.0},
        saved_metrics={
            "config": {"fee_model_version": "nepse_equity_costs_v1"},
            "metrics": {
                "initial_equity": 10000.0,
                "final_equity": 10075.0,
                "total_return": 0.0075,
                "annualized_return": 0.0,
                "max_drawdown": 0.0,
                "turnover_ratio": 0.155,
            },
        },
        created_at="2024-01-01T00:00:00",
        fills=fills,
        snapshots=snapshots,
    )

    summary = ledger["summary"]
    assert summary["trade_fills"] == 2
    assert summary["closed_lots"] == 1
    assert summary["open_lots"] == 1
    assert summary["realized_gross_pnl"] == 50.0
    assert summary["realized_net_pnl"] == 40.0
    assert summary["realized_fees"] == 10.0
    assert summary["unrealized_gross_pnl"] == 40.0
    assert summary["unrealized_net_pnl"] == 35.0
    assert summary["remaining_entry_fees"] == 5.0
    assert summary["total_transaction_costs"] == 15.0
    assert ledger["closed_lots"][0]["quantity"] == 5.0
    assert ledger["closed_lots"][0]["net_pnl"] == 40.0
    assert ledger["closed_lots"][0]["entry_fill_id"] == 1
    assert ledger["closed_lots"][0]["exit_fill_id"] == 2
    assert ledger["open_lots"][0]["quantity_remaining"] == 5.0
    assert ledger["open_lots"][0]["unrealized_net_pnl"] == 35.0
    assert ledger["symbol_attribution"][0]["open_quantity"] == 5.0

    daily = ledger["daily_attribution"]
    assert [row["attributed_net_pnl"] for row in daily] == [0.0, 40.0, 45.0, -10.0]
    assert [row["reconciliation_status"] for row in daily] == [
        "balanced",
        "balanced",
        "balanced",
        "balanced",
    ]
    assert all(abs(row["reconciliation_difference"]) <= 0.05 for row in daily)


def test_fifo_ledger_preserves_multiple_entry_lots_and_paginates() -> None:
    fills = [
        _fill(1, "BUY", 10, 100.0, "2024-02-01T09:00:00", 10.0),
        _fill(2, "BUY", 10, 110.0, "2024-02-02T09:00:00", 11.0),
        _fill(3, "SELL", 12, 120.0, "2024-02-03T09:00:00", 12.0),
    ]
    snapshot = _snapshot(
        "2024-02-03",
        10000.0,
        9000.0,
        {
            "NABIL": {
                "quantity": 8,
                "entry_price": 110.0,
                "mark_price": 125.0,
                "market_value": 1000.0,
                "unrealized_pnl": 120.0,
                "entry_date": "2024-02-02",
            }
        },
    )

    ledger = build_backtest_ledger(
        backtest_id=9,
        strategy_id=3,
        config={"initial_capital": 10000.0},
        saved_metrics={"metrics": {"initial_equity": 10000.0, "final_equity": 10000.0}},
        created_at=None,
        fills=fills,
        snapshots=[snapshot],
        limit=1,
        offset=0,
    )

    assert ledger["closed_lots_total"] == 2
    assert len(ledger["closed_lots"]) == 1
    assert ledger["closed_lots"][0]["entry_fill_id"] == 1
    assert ledger["closed_lots"][0]["quantity"] == 10.0
    assert ledger["pagination"]["has_more_closed_lots"] is True
    assert ledger["summary"]["unmatched_sell_quantity"] == 0.0
    assert ledger["open_lots"][0]["entry_fill_id"] == 2
    assert ledger["open_lots"][0]["quantity_remaining"] == 8.0
    assert ledger["open_lots"][0]["entry_fee_remaining"] == 8.8


def test_saved_backtest_history_and_ledger_api(db_session: Session, client) -> None:
    stock = Stock(
        symbol="NABIL",
        name="Nabil Bank",
        instrument_type="ordinary",
        is_active=True,
    )
    strategy = Strategy(
        name="ledger-api-strategy",
        version="1.0",
        config={"symbols": ["NABIL"]},
    )
    db_session.add_all([stock, strategy])
    db_session.flush()

    backtest = Backtest(
        strategy_id=strategy.id,
        config={"initial_capital": 10000.0},
        metrics={
            "config": {
                "initial_capital": 10000.0,
                "fee_model_version": "nepse_equity_costs_v1",
            },
            "metrics": {
                "initial_equity": 10000.0,
                "final_equity": 10039.376544,
                "net_profit": 40.0,
                "total_return": 0.004,
                "total_trades": 1,
                "closed_round_trips": 0,
            },
            "trades": [
                {
                    "symbol": "NABIL",
                    "action": "BUY",
                    "quantity": 10.0,
                    "price": 100.05,
                    "timestamp": "2024-03-01T09:00:00",
                    "transaction_cost": 10.123456,
                    "broker_commission": 9.5,
                    "sebon_fee": 0.15,
                    "dp_charge": 0.473456,
                    "fee_model_version": "nepse_equity_costs_v1",
                    "fill_rate": 0.9,
                }
            ],
        },
    )
    db_session.add(backtest)
    db_session.flush()

    db_session.add(
        Trade(
            backtest_id=backtest.id,
            stock_id=stock.id,
            action="BUY",
            quantity=10,
            price=Decimal("100.05"),
            timestamp=datetime(2024, 3, 1, 9, 0),
            transaction_cost=Decimal("10.1235"),
            fill_rate=Decimal("0.9000"),
        )
    )
    db_session.add(
        PortfolioSnapshot(
            backtest_id=backtest.id,
            date=date(2024, 3, 1),
            equity=Decimal("10039.376544"),
            cash=Decimal("8989.376544"),
            positions={
                "NABIL": {
                    "quantity": 10,
                    "entry_price": 100.05,
                    "mark_price": 105.0,
                    "market_value": 1050.0,
                    "unrealized_pnl": 49.5,
                    "entry_date": "2024-03-01",
                }
            },
        )
    )
    db_session.commit()

    saved_run_response = client.get(f"/strategies/backtests/{backtest.id}")
    assert saved_run_response.status_code == 200
    saved_trade = saved_run_response.json()["metrics"]["trades"][0]
    assert saved_trade["transaction_cost"] == 10.123456

    history_response = client.get("/strategies/backtests/history")
    assert history_response.status_code == 200
    history = history_response.json()
    assert history[0]["id"] == backtest.id
    assert history[0]["strategy_name"] == "ledger-api-strategy"
    assert history[0]["trade_fills"] == 1

    ledger_response = client.get(f"/strategies/backtests/{backtest.id}/ledger")
    assert ledger_response.status_code == 200
    ledger = ledger_response.json()
    assert ledger["backtest_id"] == backtest.id
    assert ledger["summary"]["trade_fills"] == 1
    assert ledger["fills"][0]["broker_commission"] == 9.5
    # The saved JSON execution record retains precision beyond the compatibility column.
    assert ledger["fills"][0]["transaction_cost"] == 10.123456
    assert ledger["fills"][0]["fill_rate"] == 0.9
    assert ledger["open_lots"][0]["quantity_remaining"] == 10.0

    missing = client.get("/strategies/backtests/999999/ledger")
    assert missing.status_code == 404
