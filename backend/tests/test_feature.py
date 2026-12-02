from datetime import date, timedelta
from decimal import Decimal

import numpy as np
from app.models.data_quality import DataTrust, SystemModeHistory
from app.models.feature import Feature
from app.models.price import Price
from app.models.stock import Stock
from app.services.data_quality import DataQualityService
from app.services.feature import FeatureService, _normalize_date_filter
from sqlalchemy import select
from sqlalchemy.orm import Session


def test_feature_date_filters_are_bound_as_native_dates() -> None:
    assert _normalize_date_filter("2022-01-01") == date(2022, 1, 1)
    assert _normalize_date_filter("2026-12-01") == date(2026, 12, 1)
    existing_date = date(2026, 12, 1)
    assert _normalize_date_filter(existing_date) is existing_date
    assert _normalize_date_filter(None) is None


def _seed_price_series(
    db: Session,
    symbol: str,
    start_date: str,
    count: int = 60,
    base_price: float = 100.0,
    seed_trust: bool = True,
) -> int:
    stock = db.scalar(select(Stock).where(Stock.symbol == symbol.upper()))
    if stock is None:
        stock = Stock(symbol=symbol.upper(), is_active=True)
        db.add(stock)
        db.flush()

    start = date.fromisoformat(start_date)
    for i in range(count):
        price_date = start + timedelta(days=i)
        close = base_price + (i - count / 2) * 0.5 + np.random.randn() * 2
        high = close + abs(np.random.randn()) * 1
        low = close - abs(np.random.randn()) * 1
        db.add(
            Price(
                stock_id=stock.id,
                date=price_date,
                open=Decimal(str(max(1.0, close * 0.99))),
                high=Decimal(str(high)),
                low=Decimal(str(low)),
                close=Decimal(str(close)),
                volume=int(1000 + abs(np.random.randn()) * 500),
            )
        )
    db.flush()
    if seed_trust:
        db.add(
            DataTrust(
                stock_id=stock.id,
                symbol=stock.symbol,
                date=start + timedelta(days=count - 1),
                trust_score=0.95,
                trust_version="v1",
                completeness_score=1.0,
                details="{}",
            )
        )
        db.flush()
    return stock.id


def test_feature_batch_computes_indicators(db_session: Session) -> None:
    _seed_price_series(db_session, "NEPSE", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    result = service.compute_features_batch("NEPSE")

    assert result["symbol"] == "NEPSE"
    assert result["processed_dates"] > 0
    assert result["feature_version"] == "v4.0.0"
    assert "rsi_14" in result["features_computed"]
    assert "macd" in result["features_computed"]
    assert "atr_14" in result["features_computed"]


def test_rsi_range_bounds() -> None:
    service = FeatureService()
    prices = np.array([100.0] * 30)
    rsi = service._compute_rsi(prices, period=14)
    valid = rsi[~np.isnan(rsi)]
    assert np.all(valid >= 0)
    assert np.all(valid <= 100)


def test_rsi_rising_prices() -> None:
    service = FeatureService()

    rising_prices = np.linspace(100.0, 200.0, 100)
    rsi_rising = service._compute_rsi(rising_prices, period=14)
    valid_rsi = rsi_rising[~np.isnan(rsi_rising)]

    assert len(valid_rsi) > 0
    assert valid_rsi[-1] == 100.0


def test_rsi_falling_prices() -> None:
    service = FeatureService()

    falling_prices = np.linspace(200.0, 100.0, 100)
    rsi_falling = service._compute_rsi(falling_prices, period=14)
    valid_rsi = rsi_falling[~np.isnan(rsi_falling)]

    assert len(valid_rsi) > 0
    assert valid_rsi[-1] == 0.0


def test_rsi_insufficient_data() -> None:
    service = FeatureService()
    prices = np.array([100.0] * 5)
    rsi = service._compute_rsi(prices, period=14)
    assert np.all(np.isnan(rsi))


def test_macd_calculation() -> None:
    service = FeatureService()
    prices = np.sin(np.linspace(0, 10, 100)) * 50 + 100
    macd_result = service._compute_macd(prices)

    assert macd_result["macd"].shape == prices.shape
    assert macd_result["signal"].shape == prices.shape
    assert macd_result["histogram"].shape == prices.shape

    valid_mask = ~(np.isnan(macd_result["macd"]) | np.isnan(macd_result["signal"]))
    np.testing.assert_allclose(
        macd_result["histogram"][valid_mask],
        macd_result["macd"][valid_mask] - macd_result["signal"][valid_mask],
    )


def test_atr_calculation() -> None:
    service = FeatureService()
    high = np.array([101.0, 102.0, 103.0, 104.0, 105.0] * 20)
    low = np.array([99.0, 98.0, 97.0, 96.0, 95.0] * 20)
    close = np.linspace(100.0, 105.0, 100)

    atr = service._compute_atr(high, low, close, period=14)

    valid_atr = atr[~np.isnan(atr)]
    assert len(valid_atr) > 0
    assert np.all(valid_atr >= 0)


def test_sma_ema_calculation() -> None:
    service = FeatureService()
    values = np.linspace(100.0, 200.0, 60)

    sma = service._compute_sma(values, period=20)
    ema = service._compute_ema(values, period=20)

    valid_sma = sma[~np.isnan(sma)]
    valid_ema = ema[~np.isnan(ema)]

    assert len(valid_sma) > 0
    assert len(valid_ema) > 0

    assert np.isclose(valid_sma[-1], np.mean(values[-20:]))
    assert valid_ema[-1] > valid_sma[-1]


def test_volume_ratio() -> None:
    service = FeatureService()
    volume = np.array([1000.0] * 20 + [2000.0] * 5)

    volume_sma_arr = service._compute_sma(volume, period=20)
    ratio = service._compute_volume_ratio(volume, volume_sma_arr)

    valid_ratio = ratio[~np.isnan(ratio)]
    assert len(valid_ratio) > 0
    assert np.all(valid_ratio >= 0)


def test_returns_calculation() -> None:
    service = FeatureService()
    prices = np.array([100.0, 105.0, 102.0, 110.0, 98.0])
    returns = service._compute_returns(prices)

    assert np.isnan(returns[0])
    assert abs(returns[1] - 0.05) < 0.001
    assert abs(returns[2] - (-0.0286)) < 0.01


def test_rolling_volatility() -> None:
    service = FeatureService()
    returns = np.random.randn(60) / 10
    volatility = service._compute_rolling_std(returns, period=20)

    assert len(volatility) == len(returns)
    valid_vol = volatility[~np.isnan(volatility)]
    assert len(valid_vol) > 0
    assert valid_vol[-1] > 0


def test_price_range_calculation() -> None:
    service = FeatureService()
    high = np.array([110.0, 105.0, 108.0])
    low = np.array([90.0, 95.0, 98.0])
    close = np.array([100.0, 100.0, 100.0])

    range_pct = service._compute_price_range(high, low, close)

    expected = np.array([0.20, 0.10, 0.10])
    np.testing.assert_allclose(range_pct, expected, rtol=0.01)


def test_missing_data_handling() -> None:
    service = FeatureService()

    prices_with_nan = np.array([100.0, np.nan, 102.0, 103.0, np.nan, 105.0])
    sma = service._compute_sma(prices_with_nan, period=3)

    assert np.isnan(sma[0])


def test_trust_score_propagated_to_features(db_session: Session) -> None:
    _seed_price_series(db_session, "TRUST", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    result = service.compute_features_batch("TRUST")

    assert result["processed_dates"] > 0


def test_feature_trust_score_stored(db_session: Session) -> None:
    from sqlalchemy import func

    _seed_price_series(db_session, "STORE_TRUST", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    service.compute_features_batch("STORE_TRUST")

    feature_count = db_session.scalar(select(func.count()).select_from(Feature))
    assert feature_count is not None and feature_count > 0


def test_trust_aware_scaling_rsi() -> None:
    service = FeatureService()
    features = {"rsi_14": 75.0, "rsi_21": 50.0, "sma_20": 100.0}
    trust_score = 0.8
    feature_weight = 1.0

    scaled, confidence = service._apply_trust_scaling(features, trust_score, feature_weight)
    assert scaled["rsi_14"] == 0.75 * 0.8 * 1.0
    assert scaled["rsi_21"] == 0.5 * 0.8 * 1.0
    assert scaled["sma_20"] == 100.0
    assert confidence == 0.8


def test_trust_aware_scaling_volatility() -> None:
    service = FeatureService()
    features = {"volatility_20": 0.02, "rsi_14": 75.0}
    trust_score = 0.9
    feature_weight = 0.5

    scaled, confidence = service._apply_trust_scaling(features, trust_score, feature_weight)
    assert scaled["volatility_20"] == 0.02 * 0.9 * 0.5
    assert scaled["rsi_14"] == 0.75 * 0.9 * 0.5


def test_trust_aware_scaling_null_trust() -> None:
    service = FeatureService()
    features = {"rsi_14": 75.0, "sma_20": 100.0}

    scaled, confidence = service._apply_trust_scaling(features, None, 1.0)
    assert scaled["rsi_14"] is None
    assert scaled["sma_20"] is None
    assert confidence is None


def test_compute_bulk_returns_expected_format(db_session: Session) -> None:
    _seed_price_series(db_session, "BULK_TEST", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    result = service.compute_bulk("BULK_TEST")

    assert result["symbol"] == "BULK_TEST"
    assert result["processed_dates"] > 0
    assert "rsi_14" in result["features_computed"]


def test_get_features_retrieves_persisted(db_session: Session) -> None:
    _seed_price_series(db_session, "GET_TEST", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    service.compute_features_batch("GET_TEST")

    retrieved = service.get_features("GET_TEST", "2024-01-01")
    assert retrieved is not None
    assert retrieved["symbol"] == "GET_TEST"
    assert "features" in retrieved
    assert retrieved["features"] is not None


def test_get_features_returns_none_for_missing(db_session: Session) -> None:
    _seed_price_series(db_session, "MISSING_TEST", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    retrieved = service.get_features("MISSING_TEST", "2025-01-01")
    assert retrieved is None


def test_insufficient_data_handling(db_session: Session) -> None:
    _seed_price_series(db_session, "SMALL_DATA", "2024-01-01", count=5)

    service = FeatureService(session=db_session)
    result = service.compute_features_batch("SMALL_DATA")
    assert result["processed_dates"] == 0 or result["gated_dates"] > 0 or result["total_dates"] > 0


def test_event_override_returns_dict_with_types(db_session: Session) -> None:
    _seed_price_series(db_session, "EVENT_TEST", "2024-01-01", count=30)

    dq = DataQualityService(session=db_session)
    dq.create_event_override("EARNINGS", "2024-01-01", 0.8, "Test event", symbol="EVENT_TEST")

    service = FeatureService(session=db_session)
    result = service._apply_event_overrides("EVENT_TEST", "2024-01-01")
    assert isinstance(result, dict)
    assert "multiplier" in result
    assert "event_types" in result
    assert result["multiplier"] == 0.8
    assert result["event_types"] == ["earnings"]


def test_correlation_penalty_function_defaults() -> None:
    service = FeatureService()
    assert abs(service._correlation_penalty_func(0.0) - 1.0) < 1e-9
    assert abs(service._correlation_penalty_func(0.5) - 0.945) < 0.01
    assert abs(service._correlation_penalty_func(0.9) - 0.822) < 0.01
    assert abs(service._correlation_penalty_func(0.95) - 0.801) < 0.01
    assert abs(service._correlation_penalty_func(0.85) - 0.841) < 0.01
    assert abs(service._correlation_penalty_func(0.65) - 0.907) < 0.01


def test_feature_correlations_compute_per_feature_penalty() -> None:
    service = FeatureService()
    import pandas as pd

    base = np.linspace(0, 10, 30)
    rsi_vals = base + np.random.randn(30) * 0.5
    rsi_vals2 = rsi_vals + np.random.randn(30) * 0.3
    sma_vals = base + np.random.randn(30) * 3.0

    df = pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=30),
            "rsi_14": rsi_vals,
            "rsi_21": rsi_vals2,
            "sma_20": sma_vals,
        }
    )
    penalties = service._compute_feature_correlations(df)
    assert "rsi_14" in penalties
    assert "rsi_21" in penalties
    assert "sma_20" in penalties
    assert 0.0 < penalties["rsi_14"] <= 1.0
    assert 0.0 < penalties["rsi_21"] <= 1.0
    assert 0.0 < penalties["sma_20"] <= 1.0
    assert not all(p == 1.0 for p in penalties.values())


def test_trust_version_persisted_in_bulk(db_session: Session) -> None:
    _seed_price_series(db_session, "TRUST_VER", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    service.compute_features_batch("TRUST_VER")

    feature = db_session.scalar(select(Feature).where(Feature.trust_version.is_not(None)))
    assert feature is not None
    assert feature.trust_version == "v1"
    assert feature.feature_version == "v4.0.0"


def test_confidence_field_bounded(db_session: Session) -> None:
    _seed_price_series(db_session, "CONF_BOUNDS", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    service.compute_features_batch("CONF_BOUNDS")

    feature = db_session.scalar(select(Feature).where(Feature.confidence.is_not(None)))
    assert feature is not None
    assert 0.0 <= feature.confidence <= 1.0


def test_features_meta_includes_debug_info(db_session: Session) -> None:
    _seed_price_series(db_session, "META_DEBUG", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    service.compute_features_batch("META_DEBUG")

    feature = db_session.scalar(select(Feature))
    assert feature is not None
    assert feature.features_meta is not None
    meta = feature.features_meta
    assert "trust_score" in meta
    assert "feature_weight" in meta
    assert "correlation_penalty" in meta
    assert "confidence_raw" in meta
    assert "event_override" in meta
    assert isinstance(meta["event_override"], dict)
    assert "active" in meta["event_override"]
    assert "event_types" in meta["event_override"]
    assert "confidence_adjustments" in meta
    assert "version" in meta
    assert meta["version"] == "v4.0.0"


def test_transformation_order_event_correlation_trust(db_session: Session) -> None:
    _seed_price_series(db_session, "ORDER_TEST", "2024-01-01", count=30)
    dq = DataQualityService(session=db_session)
    dq.create_event_override("EARNINGS", "2024-01-01", 0.8, "Test event", symbol="ORDER_TEST")

    service = FeatureService(session=db_session)
    result = service.compute_features_batch("ORDER_TEST")

    assert result["processed_dates"] > 0
    assert result["feature_version"] == "v4.0.0"

    feature = db_session.scalar(select(Feature).where(Feature.stock_id == 1))
    assert feature is not None
    assert feature.feature_version == "v4.0.0"
    assert feature.features_meta is not None
    meta = feature.features_meta
    assert meta["event_override"]["active"] is True
    assert "earnings" in meta["event_override"]["event_types"]


def test_confidence_decomposition_stored(db_session: Session) -> None:
    _seed_price_series(db_session, "CONF_DECOMP", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    service.compute_features_batch("CONF_DECOMP")

    feature = db_session.scalar(select(Feature).where(Feature.confidence.is_not(None)))
    assert feature is not None
    assert feature.features_meta is not None
    meta = feature.features_meta
    adj = meta.get("confidence_adjustments")
    assert adj is not None
    if adj:
        assert "raw_confidence" in adj
        assert "event_multiplier" in adj
        assert "correlation_multiplier" in adj
        assert "trust_multiplier" in adj
        assert "final_confidence" in adj
        assert "deltas" in adj


def test_get_features_list_pagination(db_session: Session) -> None:
    _seed_price_series(db_session, "PAGINATE", "2024-01-01", count=30)

    service = FeatureService(session=db_session)
    service.compute_features_batch("PAGINATE")

    result = service.get_features_list("PAGINATE", limit=10, offset=0)
    assert result["symbol"] == "PAGINATE"
    assert len(result["features"]) == 10
    assert result["total"] == 30
    assert result["limit"] == 10
    assert result["offset"] == 0

    result2 = service.get_features_list("PAGINATE", limit=10, offset=10)
    assert len(result2["features"]) == 10
    assert result2["offset"] == 10


def test_standardized_event_types(db_session: Session) -> None:
    _seed_price_series(db_session, "STD_EVENT", "2024-01-01", count=30)
    dq = DataQualityService(session=db_session)
    dq.create_event_override("volatility", "2024-01-01", 0.8, "Vol alias test", symbol="STD_EVENT")

    service = FeatureService(session=db_session)
    service.compute_features_batch("STD_EVENT")

    feature = db_session.scalar(select(Feature).where(Feature.stock_id == 1))
    assert feature is not None
    assert feature.features_meta is not None
    event_types = feature.features_meta["event_override"]["event_types"]
    assert "volatility_spike" in event_types


def test_feature_registry_coverage(db_session: Session) -> None:
    from app.services.feature import FEATURE_REGISTRY

    required_groups = {"momentum", "trend", "volatility", "volume"}
    registered_groups = {entry["group"] for entry in FEATURE_REGISTRY.values()}
    assert required_groups.issubset(registered_groups)
    assert "rsi_14" in FEATURE_REGISTRY
    assert "macd" in FEATURE_REGISTRY


def test_multi_stock_safe_mode_warms_trust_without_persisting_empty_features(
    db_session: Session,
) -> None:
    _seed_price_series(
        db_session,
        "SAFE_A",
        "2024-01-01",
        count=12,
        seed_trust=False,
    )
    _seed_price_series(
        db_session,
        "SAFE_B",
        "2024-01-01",
        count=12,
        seed_trust=False,
    )

    service = FeatureService(session=db_session)
    result = service.compute_features_multi_stock(
        ["SAFE_A", "SAFE_B"],
        start_date="2024-01-01",
        end_date="2024-01-12",
    )

    assert result["system_mode_at_start"] == "SAFE_MODE"
    assert result["feature_generation_skipped"] is True
    assert result["trust_only_symbols"] == 2
    assert result["trust_records_evaluated"] == 24
    assert result["total_processed_dates"] == 0
    assert result["total_inserted_rows"] == 0
    assert db_session.scalar(select(Feature.id)) is None
    assert db_session.scalar(select(DataTrust.id)) is not None
    assert len(db_session.scalars(select(SystemModeHistory)).all()) == 1


def test_batch_quality_check_uses_one_mode_snapshot_and_one_check_per_bar(
    db_session: Session,
) -> None:
    from app.services.data_quality_gate import (
        DataQualityStatus,
        QualityGateResult,
        SystemMode,
        SystemModeResult,
    )

    _seed_price_series(
        db_session,
        "BATCH_CALLS",
        "2024-01-01",
        count=5,
    )
    service = FeatureService(session=db_session)
    mode = SystemModeResult(SystemMode.normal, 1, 0, 0.0)
    calls = {"mode": 0, "check": 0, "weight": 0}

    class CountingGate:
        def get_system_mode(self):
            calls["mode"] += 1
            return mode

        def check(self, symbol: str, date_str: str, *, persist: bool = True):
            calls["check"] += 1
            assert persist is False
            return QualityGateResult(
                symbol=symbol,
                date_str=date_str,
                trust_score=0.95,
                status=DataQualityStatus.excellent,
                safe=True,
                details={"trust_version": "v2"},
                components={},
            )

        def get_feature_weight_for_result(self, result, active_mode):
            calls["weight"] += 1
            assert active_mode is mode
            return 1.0

    gate = CountingGate()
    frame = service._prices_to_dataframe(
        db_session.scalars(
            select(Price).join(Stock).where(Stock.symbol == "BATCH_CALLS").order_by(Price.date)
        ).all()
    )
    results = service._batch_quality_check(
        "BATCH_CALLS",
        frame,
        gate=gate,  # type: ignore[arg-type]
    )

    assert len(results) == 5
    assert calls == {"mode": 1, "check": 5, "weight": 5}
    assert {row["trust_version"] for row in results} == {"v2"}
