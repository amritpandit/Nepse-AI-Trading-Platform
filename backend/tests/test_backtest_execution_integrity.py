"""Regression tests for realistic portfolio backtest execution and metrics."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from app.models.backtest import Backtest
from app.models.portfolio_snapshot import PortfolioSnapshot
from app.models.stock import Stock
from app.services.backtest import BacktestEngine, BacktestService
from app.services.benchmark import BenchmarkService
from sqlalchemy import select
from sqlalchemy.orm import Session
from pytest import MonkeyPatch


class _AllowBacktestGate:
    def assert_safe_for_backtest(self, symbol: str, date_str: str) -> None:
        del symbol, date_str


def _run_engine(
    engine: BacktestEngine,
    monkeypatch: MonkeyPatch,
    sessions: list[date],
    prices_by_date: dict[str, dict[str, Any]],
    rsi_by_date: dict[str, float],
) -> dict[str, Any]:
    monkeypatch.setattr(
        engine,
        "_get_trading_dates",
        lambda start_date, end_date, symbols: sessions,
    )
    monkeypatch.setattr(
        engine,
        "_get_price",
        lambda symbol, date_str: prices_by_date.get(date_str),
    )
    monkeypatch.setattr(
        engine,
        "_get_features",
        lambda symbol, date_str: {"rsi_14": rsi_by_date[date_str]},
    )
    monkeypatch.setattr(engine, "gate", _AllowBacktestGate())

    strategy = SimpleNamespace(
        name="execution-integrity",
        version="1.0",
        config={
            "entry_rules": [
                {"rule": "rsi_oversold", "params": {"threshold": 30}}
            ],
            "exit_rules": [
                {"rule": "rsi_exit_long", "params": {"threshold": 70}}
            ],
            # This fixture isolates execution timing and partial exits; the separate
            # default-risk tests verify the normal 10% position-size policy.
            "risk_rules": [
                {"rule": "max_position_size", "params": {"max_pct": 0.20}}
            ],
        },
    )
    return engine.run(
        strategy=strategy,  # type: ignore[arg-type]
        symbols=["NABIL"],
        start_date=sessions[0].isoformat(),
        end_date=sessions[-1].isoformat(),
    )


def test_eod_exit_executes_next_session_open_and_partial_sells_retain_position(
    monkeypatch: MonkeyPatch,
) -> None:
    sessions = [date(2024, 1, 1) + timedelta(days=i) for i in range(5)]
    dates = [item.isoformat() for item in sessions]
    opens = [100.0, 102.0, 110.0, 111.0, 112.0]
    closes = [101.0, 103.0, 109.0, 110.0, 111.0]
    volumes = [1000, 1000, 100, 100, 200]
    prices = {
        day: {
            "open": opening,
            "high": max(opening, close),
            "low": min(opening, close),
            "close": close,
            "volume": volume,
        }
        for day, opening, close, volume in zip(
            dates, opens, closes, volumes, strict=True
        )
    }
    rsi = {
        dates[0]: 25.0,  # Entry signal from the first session's completed close.
        dates[1]: 80.0,  # Exit signal from the next session's completed close.
        dates[2]: 80.0,
        dates[3]: 80.0,
        dates[4]: 80.0,
    }
    engine = BacktestEngine(
        initial_capital=Decimal("100000"),
        commission_rate=Decimal("0"),
        slippage_bps=Decimal("0"),
        min_volume_threshold=100,
        execution_delay_bars=1,
    )

    result = _run_engine(engine, monkeypatch, sessions, prices, rsi)

    trades = result["trades"]
    assert [(item["action"], item["quantity"]) for item in trades] == [
        ("BUY", 100.0),
        ("SELL", 30.0),
        ("SELL", 30.0),
        ("SELL", 40.0),
    ]
    # The closing-indicator exit at Jan 2 cannot fill at Jan 2's close.
    assert trades[0]["timestamp"] == "2024-01-02T09:00:00"
    assert trades[1]["timestamp"] == "2024-01-03T09:00:00"
    assert trades[1]["price"] == 110.0
    assert trades[2]["timestamp"] == "2024-01-04T09:00:00"
    assert trades[3]["timestamp"] == "2024-01-05T09:00:00"

    curve = result["equity_curve"]
    assert curve[1]["positions"]["NABIL"]["quantity"] == 100
    assert curve[2]["positions"]["NABIL"]["quantity"] == 70
    assert curve[3]["positions"]["NABIL"]["quantity"] == 40
    assert curve[4]["positions"] == {}


def test_pending_entry_waits_for_a_real_open_instead_of_using_same_day_close(
    monkeypatch: MonkeyPatch,
) -> None:
    sessions = [date(2024, 1, 1) + timedelta(days=i) for i in range(3)]
    dates = [item.isoformat() for item in sessions]
    prices: dict[str, dict[str, Any]] = {
        dates[0]: {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 1000,
        },
        dates[1]: {
            "open": None,
            "high": 121.0,
            "low": 119.0,
            "close": 120.0,
            "volume": 1000,
        },
        dates[2]: {
            "open": 130.0,
            "high": 131.0,
            "low": 129.0,
            "close": 130.0,
            "volume": 1000,
        },
    }
    rsi = {dates[0]: 25.0, dates[1]: 50.0, dates[2]: 50.0}
    engine = BacktestEngine(
        initial_capital=Decimal("100000"),
        commission_rate=Decimal("0"),
        slippage_bps=Decimal("0"),
        min_volume_threshold=100,
        execution_delay_bars=1,
    )

    result = _run_engine(engine, monkeypatch, sessions, prices, rsi)

    assert len(result["trades"]) == 1
    trade = result["trades"][0]
    assert trade["action"] == "BUY"
    assert trade["timestamp"] == "2024-01-03T09:00:00"
    assert trade["price"] == 130.0


def test_zero_execution_delay_is_normalized_to_next_session() -> None:
    engine = BacktestEngine(execution_delay_bars=0)
    assert engine.execution_delay_bars == 1


def test_annualized_return_is_compounded_over_observed_sessions() -> None:
    engine = BacktestEngine()
    equity_curve = [
        {
            "date": (date(2024, 1, 1) + timedelta(days=i)).isoformat(),
            "equity": 1000.0 * (1.21 ** (i / 252)),
        }
        for i in range(253)
    ]

    assert abs(engine._calculate_annualized_return(equity_curve) - 0.21) < 1e-9
    assert engine._calculate_annualized_return(equity_curve[:1]) == 0.0
    assert engine._calculate_annualized_return(
        [{**equity_curve[0], "equity": 1000.0}, {**equity_curve[-1], "equity": 0.0}]
    ) == -1.0


def test_benchmark_annualized_return_uses_compounded_sessions() -> None:
    equity_curve = [
        {
            "date": (date(2024, 1, 1) + timedelta(days=i)).isoformat(),
            "equity": 1000.0 * (1.21 ** (i / 252)),
            "cash": 0.0,
            "positions_value": 1000.0 * (1.21 ** (i / 252)),
        }
        for i in range(253)
    ]

    result = BenchmarkService()._calculate_benchmark_metrics(equity_curve)

    assert abs(result["annualized_return"] - 0.21) < 1e-6


def test_backtest_snapshots_persist_holdings_detail(db_session: Session) -> None:
    from app.models.strategy import Strategy

    stock = Stock(symbol="NABIL", instrument_type="ordinary", is_active=True)
    strategy = Strategy(name="snapshot", version="1.0", config={"symbols": ["NABIL"]})
    db_session.add_all([stock, strategy])
    db_session.flush()
    backtest = Backtest(strategy_id=strategy.id, config={})
    db_session.add(backtest)
    db_session.commit()

    service = BacktestService(session=db_session)
    service._persist_trades_and_snapshots(
        db_session,
        backtest.id,
        [
            {
                "date": "2024-01-01",
                "equity": 1000.0,
                "cash": 500.0,
                "positions_value": 500.0,
                "positions": {
                    "NABIL": {
                        "quantity": 5,
                        "entry_price": 90.0,
                        "mark_price": 100.0,
                        "market_value": 500.0,
                        "unrealized_pnl": 50.0,
                        "entry_date": "2023-12-20",
                    }
                },
            }
        ],
        [],
    )

    snapshot = db_session.scalar(
        select(PortfolioSnapshot).where(PortfolioSnapshot.backtest_id == backtest.id)
    )
    assert snapshot is not None
    assert snapshot.positions["NABIL"]["quantity"] == 5
    assert snapshot.positions["NABIL"]["unrealized_pnl"] == 50.0


def test_default_portfolio_risk_rules_apply_when_strategy_has_no_rules() -> None:
    engine = BacktestEngine(initial_capital=Decimal("1000000"))
    rules = engine._effective_risk_rules([])

    assert {rule["rule"] for rule in rules} == {
        "max_position_size",
        "single_stock_exposure",
        "max_open_positions",
        "cash_reserve",
    }
    sized = engine._check_risk(
        {
            "cash": 1000000.0,
            "equity": 1000000.0,
            "initial_capital": 1000000.0,
            "price": 100.0,
            "positions": {},
        },
        rules,
        "NABIL",
    )
    assert sized["max_quantity"] == 1000

    full_portfolio = engine._check_risk(
        {
            "cash": 500000.0,
            "equity": 1000000.0,
            "initial_capital": 1000000.0,
            "price": 100.0,
            "positions": {f"STOCK{i}": object() for i in range(5)},
        },
        rules,
        "NABIL",
    )
    assert full_portfolio["max_quantity"] == 0

    reserve_protected = engine._check_risk(
        {
            "cash": 100000.0,
            "equity": 1000000.0,
            "initial_capital": 1000000.0,
            "price": 100.0,
            "positions": {},
        },
        rules,
        "NABIL",
    )
    assert reserve_protected["max_quantity"] == 0


def test_custom_portfolio_rule_overrides_only_its_default() -> None:
    engine = BacktestEngine()
    rules = engine._effective_risk_rules(
        [{"rule": "max_position_size", "params": {"max_pct": 0.05}}]
    )

    assert len(rules) == 4
    assert next(rule for rule in rules if rule["rule"] == "max_position_size")[
        "params"
    ]["max_pct"] == 0.05
    assert {rule["rule"] for rule in rules} == {
        "max_position_size",
        "single_stock_exposure",
        "max_open_positions",
        "cash_reserve",
    }


def test_portfolio_metrics_include_allocation_turnover_and_closed_lots() -> None:
    engine = BacktestEngine(initial_capital=Decimal("1000"))
    equity_curve = [
        {
            "date": "2024-01-01",
            "equity": 1000.0,
            "cash": 800.0,
            "positions_value": 200.0,
            "positions": {"AAA": {"market_value": 200.0}},
        },
        {
            "date": "2024-01-02",
            "equity": 1100.0,
            "cash": 700.0,
            "positions_value": 400.0,
            "positions": {
                "AAA": {"market_value": 200.0},
                "BBB": {"market_value": 200.0},
            },
        },
    ]
    trades = [
        {
            "symbol": "AAA",
            "action": "BUY",
            "quantity": 2,
            "price": 100.0,
            "transaction_cost": 0.0,
            "timestamp": "2024-01-02T09:00:00",
        },
        {
            "symbol": "AAA",
            "action": "SELL",
            "quantity": 2,
            "price": 110.0,
            "transaction_cost": 0.0,
            "timestamp": "2024-01-03T09:00:00",
        },
    ]

    metrics = engine._calculate_metrics(equity_curve, trades)

    assert metrics["observed_sessions"] == 2
    assert metrics["average_equity"] == 1050.0
    assert metrics["market_exposure_pct"] == 1.0
    assert metrics["initial_equity"] == 1000.0
    assert metrics["final_equity"] == 1100.0
    assert metrics["net_profit"] == 100.0
    assert metrics["total_return"] == 0.1
    assert metrics["closed_round_trips"] == 1
    assert metrics["winning_round_trips"] == 1
    assert metrics["realized_net_pnl"] == 20.0
    assert metrics["total_traded_notional"] == 420.0
    assert metrics["turnover_ratio"] == 0.4
    assert metrics["max_open_positions_observed"] == 2
    assert metrics["max_single_stock_exposure_pct"] == 0.2
    assert metrics["average_cash_pct"] == 0.718182
    assert metrics["average_invested_pct"] == 0.281818
    assert metrics["max_invested_pct"] == 0.363636
    assert metrics["sortino_ratio"] is None


def test_sortino_ratio_uses_downside_deviation_only() -> None:
    engine = BacktestEngine()

    ratio = engine._calculate_sortino([0.02, -0.01, 0.01])

    assert ratio is not None
    assert ratio > 0
    assert engine._calculate_sortino([]) is None
    assert engine._calculate_sortino([0.01, 0.02]) is None
