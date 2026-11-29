"""Tests for universe-level chronological score-model validation."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.benchmark import NEPSEIndex
from app.models.price import Price
from app.models.stock import Stock
from app.services.stock_sector_research import _net_buy_event_return
from app.services.universe_score_validation import UniverseScoreValidationService


def _seed_validation_history(db_session: Session) -> None:
    stocks = [
        Stock(
            symbol="AAA",
            name="AAA Commercial Bank",
            sector="Commercial Bank",
            instrument_type="ordinary",
            is_active=True,
        ),
        Stock(
            symbol="BBB",
            name="BBB Commercial Bank",
            sector="Commercial Bank",
            instrument_type="ordinary",
            is_active=True,
        ),
        Stock(
            symbol="INACTIVE",
            name="Inactive Commercial Bank",
            sector="Commercial Bank",
            instrument_type="ordinary",
            is_active=False,
        ),
    ]
    db_session.add_all(stocks)
    db_session.flush()

    start = date(2024, 1, 1)
    for index in range(320):
        day = start + timedelta(days=index)
        market_close = Decimal(str(2000.0 + index * 0.2))
        db_session.add(
            NEPSEIndex(
                date=day,
                open=market_close - Decimal("0.1"),
                high=market_close + Decimal("0.3"),
                low=market_close - Decimal("0.3"),
                close=market_close,
                volume=100000,
            )
        )
        for stock, base, slope, acceleration in (
            (stocks[0], 100.0, 0.18, 0.0010),
            (stocks[1], 80.0, 0.24, 0.0015),
        ):
            close = Decimal(str(base + index * slope + index * index * acceleration))
            db_session.add(
                Price(
                    stock_id=stock.id,
                    date=day,
                    open=close - Decimal("0.1"),
                    high=close + Decimal("0.3"),
                    low=close - Decimal("0.3"),
                    close=close,
                    volume=1000 + index * 5,
                )
            )
    db_session.commit()


def test_universe_validation_returns_chronological_holdout_results(
    client: TestClient,
    db_session: Session,
) -> None:
    _seed_validation_history(db_session)

    response = client.get(
        "/research/validation/universe",
        params={
            "sector": "Commercial Bank",
            "limit": 1,
            "min_samples": 1,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["model_version"] == "sector-stock-score-v1"
    assert payload["sector_filter"] == "Commercial Bank"
    assert payload["eligible_symbols_in_cohort"] == 2
    assert payload["symbols_analyzed"] == 1
    assert payload["minimum_buy_samples_for_ranking"] == 1
    assert len(payload["results"]) == 1

    result = payload["results"][0]
    assert result["symbol"] == "AAA"
    assert result["validation_status"] == "evaluated"
    assert result["test_start_date"] is not None
    assert result["test_end_date"] is not None
    assert result["clean_history_bars"] == 320
    assert set(result["horizons"]) == {"5", "10", "20"}
    assert isinstance(result["horizons"]["20"]["buy_samples"], int)
    assert "buy_mean_gross_return_pct" in result["horizons"]["20"]
    assert "buy_mean_entry_fee_npr" in result["horizons"]["20"]
    assert "buy_mean_exit_fee_npr" in result["horizons"]["20"]
    assert "buy_mean_total_fee_npr" in result["horizons"]["20"]
    assert "buy_mean_fee_drag_pct" in result["horizons"]["20"]
    assert result["rank_eligible"] is (
        result["horizons"]["20"]["buy_samples"] >= 1
        and result["horizons"]["20"]["nepse_benchmark_samples"] >= 1
        and result["horizons"]["20"]["mean_excess_vs_nepse_pct"] is not None
    )
    assert payload["methodology"]["portfolio_simulation"] is False
    assert payload["methodology"]["corporate_action_adjusted"] is False

    next_batch = client.get(
        "/research/validation/universe",
        params={
            "sector": "Commercial Bank",
            "limit": 1,
            "offset": 1,
            "min_samples": 1,
        },
    )
    assert next_batch.status_code == 200
    assert next_batch.json()["results"][0]["symbol"] == "BBB"


def test_universe_validation_rejects_invalid_limits(client: TestClient) -> None:
    response = client.get(
        "/research/validation/universe",
        params={"limit": 101},
    )
    assert response.status_code == 422

    invalid_offset = client.get(
        "/research/validation/universe",
        params={"offset": 501},
    )
    assert invalid_offset.status_code == 422



def test_expanding_walk_forward_uses_three_ordered_non_overlapping_test_folds(
    db_session: Session,
) -> None:
    _seed_validation_history(db_session)
    result = UniverseScoreValidationService(db_session).walk_forward(
        sector="Commercial Bank",
        limit=2,
        min_samples=1,
        folds=3,
        initial_train_fraction=0.50,
    )

    assert result["validation_method"] == "expanding_walk_forward_fixed_rule"
    assert result["fold_count"] == 3
    assert result["symbols_analyzed"] == 2
    assert result["methodology"]["portfolio_simulation"] is False
    assert result["methodology"]["model_training"].startswith("The score model is a frozen")
    assert result["methodology"]["buy_costs"]["model_version"] == "nepse_equity_costs_v1"
    assert result["methodology"]["buy_costs"]["reference_trade_notional_npr"] == 100000.0
    assert result["methodology"]["buy_costs"]["dp_fee_applies_to"] == ["BUY", "SELL"]
    assert result["methodology"]["buy_costs"]["capital_gains_tax_included"] is False
    assert isinstance(result["unsupported_fee_schedule_events"], int)
    assert isinstance(result["reference_size_rejections"], int)
    for stock_result in result["results"]:
        assert stock_result["completed_folds"] == 3
        assert stock_result["validation_status"] == "evaluated"
        folds = stock_result["folds"]
        assert [item["fold"] for item in folds] == [1, 2, 3]
        for previous, current in zip(folds[:-1], folds[1:], strict=True):
            assert previous["test_end_date"] < current["test_start_date"]
            assert previous["initial_history_end"] < current["test_start_date"]
        assert set(stock_result["horizons"]) == {"5", "10", "20"}
        assert stock_result["rank_eligible"] is False or (
            stock_result["horizons"]["20"]["buy_samples"] >= 1
            and stock_result["folds_with_20d_samples"] >= 2
        )


def test_walk_forward_rejects_too_many_folds(
    db_session: Session,
) -> None:
    service = UniverseScoreValidationService(db_session)
    try:
        service.walk_forward(folds=6)
    except ValueError as exc:
        assert "folds must be between 3 and 5" in str(exc)
    else:
        raise AssertionError("Expected invalid fold count to be rejected")



def test_fee_aware_validation_return_charges_both_transfer_sides() -> None:
    result = _net_buy_event_return(
        entry_open=100.0,
        exit_close=110.0,
        entry_date=date(2026, 11, 24),
        exit_date=date(2026, 11, 27),
    )

    assert result is not None
    assert result["quantity"] == 999
    assert result["entry_notional_npr"] == 99949.95
    assert result["exit_notional_npr"] == 109835.055
    assert result["entry_fee_npr"] == 369.82
    assert result["exit_fee_npr"] == 403.94
    assert result["total_fee_npr"] == 773.76
    assert result["fee_model_version"] == "nepse_equity_costs_v1:nepse_commission_2024"

    expected_net_return = (
        (Decimal("109835.055") - Decimal("403.94"))
        / (Decimal("99949.95") + Decimal("369.82"))
    ) - Decimal("1")
    assert abs(result["net_return"] - float(expected_net_return)) < 1e-12
    assert result["fee_drag_pct"] > 0
    assert result["gross_return"] > result["net_return"]


def test_fee_aware_validation_rejects_reference_notional_below_one_share() -> None:
    result = _net_buy_event_return(
        entry_open=150000.0,
        exit_close=160000.0,
        entry_date=date(2026, 11, 24),
        exit_date=date(2026, 11, 27),
    )
    assert result is None


def test_fee_aware_validation_fails_closed_before_verified_fee_schedule() -> None:
    try:
        _net_buy_event_return(
            entry_open=100.0,
            exit_close=110.0,
            entry_date=date(2011, 1, 1),
            exit_date=date(2011, 1, 10),
        )
    except ValueError as exc:
        assert "No verified NEPSE equity commission schedule" in str(exc)
    else:
        raise AssertionError("Expected unsupported historical fee date to fail closed")
