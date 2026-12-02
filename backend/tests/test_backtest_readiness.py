from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from app.models.backtest import Backtest
from app.models.benchmark import NEPSEIndex
from app.models.data_quality import DataTrust
from app.models.feature import Feature
from app.models.price import Price
from app.models.stock import Stock
from app.models.strategy import Strategy
from app.services.backtest import BacktestService
from app.services.backtest_readiness import BacktestReadinessService
from sqlalchemy import select
from sqlalchemy.orm import Session


def _seed_readiness_case(
    db: Session,
    *,
    feature_dates: int,
    trust_score: float | None,
) -> tuple[Strategy, Stock, list[date]]:
    stock = Stock(
        symbol="READY",
        name="Readiness Test",
        sector="Commercial Banks",
        instrument_type="ordinary",
        is_active=True,
    )
    db.add(stock)
    db.flush()

    start = date(2024, 1, 1)
    dates = [start + timedelta(days=index) for index in range(10)]
    db.add_all(
        [
            Price(
                stock_id=stock.id,
                date=day,
                open=Decimal("100"),
                high=Decimal("105"),
                low=Decimal("95"),
                close=Decimal("102"),
                volume=10000,
            )
            for day in dates
        ]
    )
    db.add_all(
        [
            NEPSEIndex(date=day, close=2500.0 + index)
            for index, day in enumerate(dates)
        ]
    )
    db.add_all(
        [
            Feature(
                stock_id=stock.id,
                date=day,
                feature_version="v1",
                trust_score=0.9,
                trust_version="v1",
                confidence=0.9,
                features_meta={},
                values={"rsi_14": 45.0, "macd": 1.0},
            )
            for day in dates[:feature_dates]
        ]
    )
    if trust_score is not None:
        db.add(
            DataTrust(
                stock_id=stock.id,
                symbol=stock.symbol,
                date=dates[-1],
                trust_score=trust_score,
                trust_version="v1",
                completeness_score=1.0,
                details="{}",
            )
        )

    strategy = Strategy(
        name="Readiness strategy",
        version="1.0",
        config={
            "symbols": [stock.symbol],
            "entry_rules": [{"rule": "rsi_oversold", "params": {"threshold": 30}}],
            "exit_rules": [{"rule": "rsi_exit_long", "params": {"threshold": 70}}],
        },
    )
    db.add(strategy)
    db.flush()
    return strategy, stock, dates


def test_readiness_blocks_safe_mode_and_missing_features_without_writes(
    db_session: Session,
) -> None:
    strategy, _stock, dates = _seed_readiness_case(
        db_session,
        feature_dates=0,
        trust_score=None,
    )
    before_trust = db_session.scalar(select(DataTrust.id))
    before_backtests = len(db_session.scalars(select(Backtest)).all())

    result = BacktestReadinessService(db_session).inspect(
        strategy_id=strategy.id,
        start_date=dates[0].isoformat(),
        end_date=dates[-1].isoformat(),
    )

    assert result["ready"] is False
    assert result["status"] == "not_ready"
    assert result["checks"]["system_mode"] == "SAFE_MODE"
    assert result["checks"]["benchmark_sessions"] == 10
    assert any("SAFE_MODE" in blocker for blocker in result["blockers"])
    assert any("no persisted features" in blocker for blocker in result["blockers"])
    assert result["write_side_effects"] is False
    assert db_session.scalar(select(DataTrust.id)) == before_trust
    assert len(db_session.scalars(select(Backtest)).all()) == before_backtests


def test_readiness_accepts_normal_trust_and_feature_coverage_at_threshold(
    db_session: Session,
) -> None:
    strategy, _stock, dates = _seed_readiness_case(
        db_session,
        feature_dates=7,
        trust_score=0.9,
    )

    result = BacktestReadinessService(db_session).inspect(
        strategy_id=strategy.id,
        start_date=dates[0].isoformat(),
        end_date=dates[-1].isoformat(),
    )

    assert result["ready"] is True
    assert result["checks"]["system_mode"] == "NORMAL"
    assert result["checks"]["unsafe_stocks"] == 0
    assert result["symbols"][0]["feature_coverage_pct"] == 70.0
    assert result["symbols"][0]["ready"] is True
    assert result["blockers"] == []


def test_readiness_rejects_coverage_below_seventy_percent(
    db_session: Session,
) -> None:
    strategy, _stock, dates = _seed_readiness_case(
        db_session,
        feature_dates=6,
        trust_score=0.9,
    )

    result = BacktestReadinessService(db_session).inspect(
        strategy_id=strategy.id,
        start_date=dates[0].isoformat(),
        end_date=dates[-1].isoformat(),
    )

    assert result["ready"] is False
    assert result["symbols"][0]["feature_coverage_pct"] == 60.0
    assert any("below 70%" in blocker for blocker in result["blockers"])


def test_backtest_service_does_not_persist_when_readiness_fails(
    db_session: Session,
) -> None:
    strategy, _stock, dates = _seed_readiness_case(
        db_session,
        feature_dates=0,
        trust_score=None,
    )
    # BacktestEngine reads the benchmark calendar through its own SessionLocal.
    db_session.commit()
    service = BacktestService(session=db_session)

    try:
        service.run_backtest(
            strategy.id,
            {
                "start_date": dates[0].isoformat(),
                "end_date": dates[-1].isoformat(),
            },
        )
    except ValueError as exc:
        message = str(exc)
        assert "Backtest readiness check failed" in message
        assert "no run was saved" in message
    else:
        raise AssertionError("Backtest must fail closed when research inputs are not ready")

    assert db_session.scalars(select(Backtest)).all() == []


def test_readiness_api_returns_symbol_level_blockers_without_writing(
    client,
    db_session: Session,
) -> None:
    strategy, _stock, dates = _seed_readiness_case(
        db_session,
        feature_dates=0,
        trust_score=None,
    )

    response = client.get(
        "/strategies/backtests/readiness",
        params={
            "strategy_id": strategy.id,
            "start_date": dates[0].isoformat(),
            "end_date": dates[-1].isoformat(),
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ready"] is False
    assert payload["checks"]["system_mode"] == "SAFE_MODE"
    assert payload["symbols"][0]["symbol"] == "READY"
    assert payload["symbols"][0]["feature_dates"] == 0
    assert payload["write_side_effects"] is False
