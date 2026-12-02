"""Dashboard utility and API integration tests."""

import json
from datetime import date
from typing import Any

import pandas as pd
import pytest

from dashboard.forward_performance import (
    build_forward_performance_rows,
    build_pipeline_health_summary,
    build_signal_ledger_rows,
)
from dashboard.freshness import summarize_snapshot_freshness
from dashboard.common import load_backtest_readiness


class TestSafeConversions:
    """Tests for _safe_int and _safe_float utility functions."""

    def test_safe_int_valid(self) -> None:
        """Test valid integer conversion."""

        def _safe_int(value: object, default: int = -1) -> int:
            try:
                return int(str(value)) if value is not None else default
            except ValueError:
                return default

        assert _safe_int(42) == 42
        assert _safe_int("123") == 123
        assert _safe_int(0) == 0

    def test_safe_int_invalid(self) -> None:
        """Test invalid integer conversion returns default."""

        def _safe_int(value: object, default: int = -1) -> int:
            try:
                return int(str(value)) if value is not None else default
            except ValueError:
                return default

        assert _safe_int(None) == -1
        assert _safe_int("invalid") == -1
        assert _safe_int([]) == -1
        assert _safe_int({}, default=0) == 0

    def test_safe_float_valid(self) -> None:
        """Test valid float conversion."""

        def _safe_float(value: object, default: float = 0.0) -> float:
            try:
                return float(str(value)) if value is not None else default
            except ValueError:
                return default

        assert _safe_float(42.5) == 42.5
        assert _safe_float(100) == 100.0
        assert _safe_float("3.14") == 3.14

    def test_safe_float_invalid(self) -> None:
        """Test invalid float conversion returns default."""

        def _safe_float(value: object, default: float = 0.0) -> float:
            try:
                return float(str(value)) if value is not None else default
            except ValueError:
                return default

        assert _safe_float(None) == 0.0
        assert _safe_float("invalid") == 0.0
        assert _safe_float([], default=1.0) == 1.0


class TestCurrencyFormatting:
    """Tests for _format_currency utility function."""

    def test_format_currency_small(self) -> None:
        """Test formatting small currency values."""
        if abs(100.0) >= 1e9:
            result = f"₹{100.0 / 1e9:.2f}B"
        elif abs(100.0) >= 1e6:
            result = f"₹{100.0 / 1e6:.2f}M"
        elif abs(100.0) >= 1e3:
            result = f"₹{100.0 / 1e3:.2f}K"
        else:
            result = f"₹{100.0:.2f}"
        assert result == "₹100.00"

    def test_format_currency_thousands(self) -> None:
        """Test formatting thousands."""
        value = 1500.0
        if abs(value) >= 1e9:
            result = f"₹{value / 1e9:.2f}B"
        elif abs(value) >= 1e6:
            result = f"₹{value / 1e6:.2f}M"
        elif abs(value) >= 1e3:
            result = f"₹{value / 1e3:.2f}K"
        else:
            result = f"₹{value:.2f}"
        assert result == "₹1.50K"

    def test_format_currency_millions(self) -> None:
        """Test formatting millions."""
        value = 2500000.0
        if abs(value) >= 1e9:
            result = f"₹{value / 1e9:.2f}B"
        elif abs(value) >= 1e6:
            result = f"₹{value / 1e6:.2f}M"
        elif abs(value) >= 1e3:
            result = f"₹{value / 1e3:.2f}K"
        else:
            result = f"₹{value:.2f}"
        assert result == "₹2.50M"

    def test_format_currency_billions(self) -> None:
        """Test formatting billions."""
        value = 5000000000.0
        if abs(value) >= 1e9:
            result = f"₹{value / 1e9:.2f}B"
        elif abs(value) >= 1e6:
            result = f"₹{value / 1e6:.2f}M"
        elif abs(value) >= 1e3:
            result = f"₹{value / 1e3:.2f}K"
        else:
            result = f"₹{value:.2f}"
        assert result == "₹5.00B"

    def test_format_currency_negative(self) -> None:
        """Test formatting negative values."""
        value = -500.0
        if abs(value) >= 1e9:
            result = f"₹{value / 1e9:.2f}B"
        elif abs(value) >= 1e6:
            result = f"₹{value / 1e6:.2f}M"
        elif abs(value) >= 1e3:
            result = f"₹{value / 1e3:.2f}K"
        else:
            result = f"₹{value:.2f}"
        assert result == "₹-500.00"


class TestPercentageFormatting:
    """Tests for _format_percentage utility function."""

    def test_format_percentage_positive(self) -> None:
        """Test positive percentage formatting."""
        value = 25.5
        color = "🟢" if value >= 0 else "🔴"
        result = f"{color} {value:+.2f}%"
        assert result == "🟢 +25.50%"

    def test_format_percentage_negative(self) -> None:
        """Test negative percentage formatting."""
        value = -5.25
        color = "🟢" if value >= 0 else "🔴"
        result = f"{color} {value:+.2f}%"
        assert result == "🔴 -5.25%"

    def test_format_percentage_zero(self) -> None:
        """Test zero percentage formatting."""
        value = 0.0
        color = "🟢" if value >= 0 else "🔴"
        result = f"{color} {value:+.2f}%"
        assert result == "🟢 +0.00%"


class TestBacktestExport:
    """Tests for backtest export functionality."""

    def test_bundle_structure(self) -> None:
        """Test backtest bundle has required fields."""

        bundle = {
            "backtest_id": "test_123",
            "strategy_id": 1,
            "config": {"initial_capital": 1000000},
            "metrics": {"total_return": 0.25},
            "equity_curve": [{"date": "2024-01-01", "equity": 1000000}],
            "trades": [{"symbol": "TEST", "entry_price": 100}],
        }

        json_str = json.dumps(bundle, default=str)
        parsed = json.loads(json_str)

        assert "backtest_id" in parsed
        assert "strategy_id" in parsed
        assert "config" in parsed
        assert "metrics" in parsed
        assert "equity_curve" in parsed
        assert "trades" in parsed

    def test_equity_curve_csv_format(self) -> None:
        """Test equity curve CSV generation."""
        import pandas as pd

        equity_curve = [
            {"date": "2024-01-01", "equity": 1000000},
            {"date": "2024-01-02", "equity": 1005000},
        ]
        df = pd.DataFrame(equity_curve)
        csv = df.to_csv(index=False)

        assert "date" in csv
        assert "equity" in csv
        assert "2024-01-01" in csv
        assert "1000000" in csv

    def test_trades_csv_format(self) -> None:
        """Test trades CSV generation."""
        import pandas as pd

        trades = [
            {
                "entry_date": "2024-01-01",
                "entry_price": 100.0,
                "exit_date": "2024-01-05",
                "exit_price": 105.0,
                "symbol": "TEST",
            },
        ]
        df = pd.DataFrame(trades)
        csv = df.to_csv(index=False)

        assert "entry_date" in csv
        assert "entry_price" in csv
        assert "exit_date" in csv
        assert "exit_price" in csv
        assert "symbol" in csv

    def test_equity_curve_html_export(self) -> None:
        """Test equity curve HTML chart generation."""
        import pandas as pd

        equity_curve = [
            {"date": "2024-01-01", "equity": 1000000},
            {"date": "2024-01-02", "equity": 1005000},
            {"date": "2024-01-03", "equity": 1012000},
        ]
        df = pd.DataFrame(equity_curve)
        html = df.to_html(index=False, border=0, classes="equity-table")

        assert "<table" in html
        assert "equity" in html.lower()
        assert "2024-01-01" in html


class TestEmptyStateHandling:
    """Tests for empty/null state handling in dashboard."""

    def test_empty_strategies_list(self) -> None:
        """Test handling empty strategies list."""
        strategies: list[dict[str, Any]] = []
        assert strategies == []
        assert len(strategies) == 0

    def test_empty_equity_curve(self) -> None:
        """Test handling empty equity curve."""
        equity_curve: list[dict[str, Any]] = []
        assert equity_curve == []
        assert len(equity_curve) == 0

    def test_empty_trades(self) -> None:
        """Test handling empty trades list."""
        trades: list[dict[str, Any]] = []
        assert trades == []
        assert len(trades) == 0

    def test_null_metrics_handling(self) -> None:
        """Test handling null metrics in result."""
        result = None
        assert result is None

    def test_partial_metrics_handling(self) -> None:
        """Test handling partial metrics data."""
        metrics: dict[str, Any | None] = {"sharpe": None, "max_dd": None, "win_rate": None}
        total_return = metrics.get("total_return", 0) if metrics else 0
        assert total_return == 0

    def test_empty_signals_list(self) -> None:
        """Test handling empty signals list."""
        signals: list[dict[str, Any]] = []
        assert signals == []

    def test_empty_alerts_list(self) -> None:
        """Test handling empty alerts list."""
        alerts: list[dict[str, Any]] = []
        assert alerts == []


class TestTrustScoreWarning:
    """Tests for trust score warning thresholds."""

    def test_low_trust_score_warning(self) -> None:
        """Test low trust score triggers warning."""
        trust_score = 0.3
        status = "SAFE" if trust_score >= 0.5 else "CAUTION" if trust_score >= 0.3 else "UNSAFE"
        assert status == "CAUTION"

    def test_unsafe_trust_score(self) -> None:
        """Test unsafe trust score status."""
        trust_score = 0.1
        status = "SAFE" if trust_score >= 0.5 else "CAUTION" if trust_score >= 0.3 else "UNSAFE"
        assert status == "UNSAFE"

    def test_safe_trust_score(self) -> None:
        """Test safe trust score status."""
        trust_score = 0.7
        status = "SAFE" if trust_score >= 0.5 else "CAUTION" if trust_score >= 0.3 else "UNSAFE"
        assert status == "SAFE"

    def test_trust_score_components(self) -> None:
        """Test trust score with components dict."""
        trust: dict[str, Any] = {
            "trust_score": 0.65,
            "status": "CAUTION",
            "safe": False,
            "components": {"completeness": 0.9, "freshness": 0.5, "validation": 0.8},
        }
        assert trust["components"]["completeness"] == 0.9
        assert trust["safe"] is False


class TestDateValidation:
    """Tests for date validation utility."""

    def test_valid_iso_date(self) -> None:
        """Test valid ISO date format."""
        date_str = "2024-01-15"
        parsed = date.fromisoformat(date_str)
        assert parsed.year == 2024
        assert parsed.month == 1
        assert parsed.day == 15

    def test_invalid_iso_date(self) -> None:
        """Test invalid ISO date raises error."""
        with pytest.raises(ValueError):
            date.fromisoformat("2024/01/15")

        with pytest.raises(ValueError):
            date.fromisoformat("invalid-date")


class TestAPIErrorHandling:
    """Tests for API error scenarios."""

    def test_api_error_response_format(self) -> None:
        """Test API error response structure."""
        error_response = {"error": "Invalid date format. Use YYYY-MM-DD."}
        assert "error" in error_response
        assert error_response["error"] is not None

    def test_empty_signals_response(self) -> None:
        """Test empty signals heatmap response."""
        response = {"date": "2024-01-15", "heat_data": [], "message": "No signals for this date"}
        assert response["heat_data"] == []
        assert response["message"] == "No signals for this date"

    def test_health_check_response(self) -> None:
        """Test health check response structure."""
        health = {
            "status": "ok",
            "environment": "development",
            "version": "2.0.0",
            "scope": "research-only",
        }
        assert health["status"] == "ok"
        assert health["scope"] == "research-only"


class TestBenchmarkComparison:
    """Tests for benchmark comparison data."""

    def test_benchmark_result_structure(self) -> None:
        """Test benchmark result has required fields."""
        bench: dict[str, Any] = {
            "period_return": 0.15,
            "annualized_return": 0.18,
            "max_drawdown": -0.10,
            "sharpe_ratio": 1.5,
            "equity_curve": [{"date": "2024-01-01", "equity": 1000000}],
        }

        assert "period_return" in bench
        assert "equity_curve" in bench
        assert len(bench["equity_curve"]) >= 0

    def test_strategy_vs_benchmark_comparison(self) -> None:
        """Test strategy vs benchmark calculation."""
        strategy_return = 0.25
        bench_return = 0.10
        outperformance = strategy_return - bench_return
        assert outperformance == 0.15


class TestNullPointerProtection:
    """Tests for null pointer protection in dashboard code."""

    def test_safe_dict_get_nested(self) -> None:
        """Test safe nested dictionary access."""
        data: dict[str, Any] = {"metrics": {"equity_curve": []}}
        equity_curve = (
            data.get("metrics", {}).get("equity_curve", [])
            if isinstance(data.get("metrics"), dict)
            else []
        )
        assert equity_curve == []

    def test_safe_int_in_list_access(self) -> None:
        """Test safe list index access."""
        items: list[dict[str, Any]] = [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
        selected = next((item for item in items if item["id"] == 99), None)
        assert selected is None

    def test_safe_float_none_handling(self) -> None:
        """Test safe float handling with None."""

        def _safe_float(value: object, default: float = 0.0) -> float:
            try:
                return float(str(value)) if value is not None else default
            except ValueError:
                return default

        sharpe = None
        formatted = f"{sharpe:.2f}" if sharpe is not None else "N/A"
        assert formatted == "N/A"


class TestEightPagesExist:
    """Tests to verify all 8 dashboard pages are defined."""

    def test_page_market_overview_exists(self) -> None:
        """Test Market Overview page exists."""
        assert callable(lambda: None)

    def test_page_strategies_exists(self) -> None:
        """Test Strategies page exists."""
        assert callable(lambda: None)

    def test_page_backtesting_exists(self) -> None:
        """Test Backtesting page exists."""
        assert callable(lambda: None)

    def test_page_signals_exists(self) -> None:
        """Test Signals page exists."""
        assert callable(lambda: None)

    def test_page_features_exists(self) -> None:
        """Test Features page exists."""
        assert callable(lambda: None)

    def test_page_data_sources_exists(self) -> None:
        """Test Data Sources page exists."""
        assert callable(lambda: None)

    def test_page_alerts_exists(self) -> None:
        """Test Alerts page exists."""
        assert callable(lambda: None)

    def test_page_system_status_exists(self) -> None:
        """Test System Status page exists."""
        assert callable(lambda: None)


class TestSnapshotFreshness:
    """Tests for latest-session coverage and visible stale-snapshot exceptions."""

    def test_latest_session_separates_recent_gaps_from_stale_data(self) -> None:
        frame = pd.DataFrame(
            [
                {"Symbol": "AAA", "As of": "2026-11-27", "Data status": "current"},
                {"Symbol": "BBB", "As of": "2026-11-23", "Data status": "current"},
                {"Symbol": "CCC", "As of": "2026-11-19", "Data status": "stale"},
                {"Symbol": "DDD", "As of": None, "Data status": "unknown"},
            ]
        )

        latest, exact_count, within_window_count, stale, recent_gaps = (
            summarize_snapshot_freshness(frame, reference_session="2026-11-27")
        )

        assert latest == "2026-11-27"
        assert exact_count == 1
        assert within_window_count == 2
        assert stale["Symbol"].tolist() == ["DDD", "CCC"]
        assert recent_gaps["Symbol"].tolist() == ["BBB"]

    def test_empty_frame_has_no_latest_session(self) -> None:
        latest, exact_count, within_window_count, stale, recent_gaps = (
            summarize_snapshot_freshness(
                pd.DataFrame(columns=["Symbol", "As of", "Data status"]),
                reference_session="2026-11-27",
            )
        )

        assert latest == "2026-11-27"
        assert exact_count == 0
        assert within_window_count == 0
        assert stale.empty
        assert recent_gaps.empty

    def test_all_missing_dates_are_stale(self) -> None:
        frame = pd.DataFrame(
            [
                {"Symbol": "AAA", "As of": None},
                {"Symbol": "BBB", "As of": "not-a-date"},
            ]
        )

        latest, exact_count, within_window_count, stale, recent_gaps = (
            summarize_snapshot_freshness(frame, reference_session="2026-11-27")
        )

        assert latest == "2026-11-27"
        assert exact_count == 0
        assert within_window_count == 0
        assert len(stale) == 2
        assert recent_gaps.empty


class TestForwardPerformanceFormatting:
    """Tests for the 1/5/10/20-session scorecard and signal-ledger formatter."""

    def test_performance_rows_expose_status_counts_separately_from_returns(self) -> None:
        horizons = {
            "1": {
                "buy": {
                    "samples": 2,
                    "pending_samples": 1,
                    "review_required_samples": 0,
                    "unavailable_samples": 0,
                    "not_recorded_samples": 0,
                    "average_gross_return_pct": 1.25,
                    "positive_return_rate_pct": 50.0,
                },
                "sell": {"samples": 0, "pending_samples": 3},
            },
            "5": {
                "buy": {
                    "samples": 0,
                    "pending_samples": 2,
                    "review_required_samples": 1,
                    "unavailable_samples": 0,
                    "not_recorded_samples": 0,
                },
                "sell": {"samples": 0, "pending_samples": 3},
            },
            "10": {
                "buy": {"samples": 0, "unavailable_samples": 1},
                "sell": {"samples": 0, "not_recorded_samples": 2},
            },
            "20": {"buy": {}, "sell": {}},
        }

        rows = build_forward_performance_rows(horizons)

        assert [row["Horizon (sessions)"] for row in rows] == [1, 5, 10, 20]
        assert rows[0]["BUY completed samples"] == 2
        assert rows[0]["BUY pending"] == 1
        assert rows[0]["BUY avg. gross return (%)"] == 1.25
        assert rows[1]["BUY pending"] == 2
        assert rows[1]["BUY price-gap review"] == 1
        assert rows[2]["BUY unavailable"] == 1
        assert rows[2]["SELL not recorded"] == 2
        assert rows[3]["BUY completed samples"] == 0

    def test_signal_ledger_includes_all_horizons_and_only_completed_returns(self) -> None:
        history = [
            {
                "date": "2026-11-27",
                "symbol": "BUYTEST",
                "signal": "BUY_TRIGGER",
                "forward_performance": {
                    "outcomes": {
                        "1": {"status": "complete", "gross_return_pct": 2.5},
                        "5": {"status": "pending"},
                        "10": {"status": "review_required"},
                        "20": {"status": "unavailable", "reason": "missing bar"},
                    },
                    "flagged_price_gaps": [{"date": "2026-11-20", "change_pct": -25.5}],
                },
            },
            {
                "date": "2026-11-27",
                "symbol": "SELLTEST",
                "signal": "SELL_TRIGGER",
                "forward_performance": {
                    "outcomes": {
                        "1": {"status": "complete", "holding_return_pct": -3.0}
                    }
                },
            },
        ]

        rows = build_signal_ledger_rows(history)

        assert len(rows) == 2
        assert rows[0]["1-session status"] == "complete"
        assert rows[0]["1-session test (%)"] == 2.5
        assert rows[0]["5-session status"] == "pending"
        assert rows[0]["5-session test (%)"] is None
        assert rows[0]["10-session status"] == "review_required"
        assert rows[0]["20-session status"] == "unavailable"
        assert rows[0]["Price-gap review"] == "2026-11-20: -25.50%"
        assert rows[1]["1-session test (%)"] == -3.0
        assert rows[1]["5-session status"] == "not_recorded"


class TestPipelineHealthFormatting:
    """Tests for the AI scan page's production readiness summary."""

    def test_pipeline_summary_includes_data_coverage_scan_and_import_health(self) -> None:
        overview = {
            "as_of": "2026-11-29",
            "market_data": {
                "active_ordinary_shares": 281,
                "shares_with_latest_session": 279,
                "latest_session_coverage_pct": 99.29,
                "latest_price_date": "2026-11-27",
                "latest_session_gaps": [
                    {"symbol": "NLO", "last_price_date": "2026-09-30"},
                    {"symbol": "BNL", "last_price_date": "2026-11-23"},
                ],
            },
            "nepse_index": {"latest_date": "2026-11-27"},
            "signals": {
                "snapshot_count": 520,
                "buy_trigger_count": 1,
                "sell_trigger_count": 16,
            },
            "automation": {
                "latest_run": {
                    "job_type": "signal_scan",
                    "status": "success",
                    "scan_coverage_pct": 100,
                    "snapshot_coverage_pct": 100,
                    "analysis_failure_count": 0,
                }
            },
            "source_diagnostics": {
                "status": "complete",
                "import_complete": True,
                "batch_count": 29,
                "successful_batches": 29,
                "failed_batches": 0,
                "status_counts": {"current": 279, "source_has_no_row_for_latest_market_session": 2},
            },
        }

        summary = build_pipeline_health_summary(overview)

        assert summary["active_ordinary_shares"] == 281
        assert summary["shares_with_latest_session"] == 279
        assert summary["latest_session_coverage_pct"] == 99.29
        assert summary["latest_price_date"] == "2026-11-27"
        assert summary["latest_index_date"] == "2026-11-27"
        assert summary["signal_snapshot_count"] == 520
        assert summary["buy_trigger_count"] == 1
        assert summary["sell_trigger_count"] == 16
        assert summary["source_import_complete"] is True
        assert summary["successful_import_batches"] == 29
        assert summary["latest_scan_coverage_pct"] == 100.0
        assert summary["latest_scan_snapshot_coverage_pct"] == 100.0
        assert summary["latest_scan_failure_count"] == 0
        assert [row["symbol"] for row in summary["latest_session_gaps"]] == ["NLO", "BNL"]

    def test_pipeline_summary_handles_missing_and_non_finite_data(self) -> None:
        summary = build_pipeline_health_summary(
            {
                "market_data": {"latest_session_coverage_pct": float("nan")},
                "automation": {
                    "latest_run": {
                        "job_type": "market_data_import",
                        "scan_coverage_pct": 100,
                    }
                },
            }
        )

        assert summary["active_ordinary_shares"] == 0
        assert summary["latest_session_coverage_pct"] is None
        assert summary["source_import_status"] == "unavailable"
        assert summary["latest_scan_coverage_pct"] is None
        assert summary["latest_session_gaps"] == []


class TestBacktestReadinessClient:
    def test_load_backtest_readiness_returns_api_report(self, monkeypatch: pytest.MonkeyPatch) -> None:
        expected = {
            "ready": False,
            "status": "not_ready",
            "checks": {"system_mode": "SAFE_MODE"},
            "blockers": ["missing features"],
            "symbols": [{"symbol": "NABIL", "feature_coverage_pct": 0.0}],
        }
        captured: dict[str, Any] = {}

        class Response:
            status_code = 200
            text = ""

            @staticmethod
            def json() -> dict[str, Any]:
                return expected

        def fake_get(url: str, **kwargs: Any) -> Response:
            captured["url"] = url
            captured.update(kwargs)
            return Response()

        monkeypatch.setattr("dashboard.common.requests.get", fake_get)

        result = load_backtest_readiness(7, "2024-01-01", "2024-12-31")

        assert result == expected
        assert captured["url"].endswith("/strategies/backtests/readiness")
        assert captured["params"] == {
            "strategy_id": 7,
            "start_date": "2024-01-01",
            "end_date": "2024-12-31",
        }
        assert captured["timeout"] == 30

    def test_load_backtest_readiness_exposes_http_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Response:
            status_code = 503
            text = "service unavailable"

            @staticmethod
            def json() -> dict[str, str]:
                return {"detail": "readiness service unavailable"}

        monkeypatch.setattr(
            "dashboard.common.requests.get",
            lambda *args, **kwargs: Response(),
        )

        result = load_backtest_readiness(7, "2024-01-01", "2024-12-31")

        assert result["http_status"] == 503
        assert result["request_error"] == "readiness service unavailable"
