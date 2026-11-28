from __future__ import annotations

import pandas as pd

from dashboard.views.interactive_charts import _build_chart_figure, _prepare_chart_frame


def test_prepare_chart_frame_sorts_and_merges_canonical_overlays() -> None:
    payload = {
        "bars": [
            {"date": "2026-01-02", "open": 11, "high": 13, "low": 10, "close": 12, "volume": 120},
            {"date": "2026-01-01", "open": 10, "high": 12, "low": 9, "close": 11, "volume": 100},
        ],
        "composite_research_model": {
            "price_history_for_chart": [
                {"date": "2026-01-01", "close": 11, "sma_200": 9.5},
                {"date": "2026-01-02", "close": 12, "sma_200": 10.0},
            ]
        },
    }

    frame = _prepare_chart_frame(payload)

    assert frame["date"].is_monotonic_increasing
    assert frame["sma_200"].tolist() == [9.5, 10.0]
    assert frame["close"].tolist() == [11, 12]


def test_prepare_chart_frame_rejects_incomplete_payload() -> None:
    assert _prepare_chart_frame({"bars": [{"date": "2026-01-01", "close": 10}]}).empty


def test_build_chart_figure_includes_interactive_price_and_requested_panels() -> None:
    bars = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=4, freq="B"),
            "open": [10, 11, 10.5, 12],
            "high": [12, 12, 12, 13],
            "low": [9, 10, 10, 11],
            "close": [11, 10.5, 11.5, 12.5],
            "volume": [100, 150, 120, 200],
            "ema_20": [10.1, 10.2, 10.3, 10.5],
            "rsi_14": [45, 48, 55, 62],
            "macd": [0.1, 0.2, 0.3, 0.4],
            "macd_signal": [0.05, 0.1, 0.15, 0.2],
            "macd_histogram": [0.05, 0.1, 0.15, 0.2],
        }
    )

    figure = _build_chart_figure(
        bars,
        "NABIL",
        "Candlestick",
        ["EMA 20"],
        ["MACD", "RSI (14)"],
        False,
    )
    names = {trace.name for trace in figure.data}
    subplot_titles = {annotation.text for annotation in figure.layout.annotations}

    assert "OHLC" in names
    assert "Volume" in names
    assert "EMA 20" in names
    assert any("MACD" in title for title in subplot_titles)
    assert figure.layout.height == 1000
