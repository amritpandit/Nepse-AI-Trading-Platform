"""Pure formatting helpers for the persisted multi-horizon signal test ledger."""

from __future__ import annotations

import math
from typing import Any

FORWARD_HORIZONS = (1, 5, 10, 20)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _percentage(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(number, 2) if math.isfinite(number) else None


def build_pipeline_health_summary(overview: Any) -> dict[str, Any]:
    """Normalize the production data-readiness and automation overview for the dashboard."""
    payload = _mapping(overview)
    market = _mapping(payload.get("market_data"))
    index = _mapping(payload.get("nepse_index"))
    signals = _mapping(payload.get("signals"))
    automation = _mapping(payload.get("automation"))
    latest_run = _mapping(automation.get("latest_run"))
    source = _mapping(payload.get("source_diagnostics"))
    gaps = market.get("latest_session_gaps")
    gaps = [row for row in gaps if isinstance(row, dict)] if isinstance(gaps, list) else []
    is_scan = latest_run.get("job_type") == "signal_scan"

    return {
        "as_of": payload.get("as_of"),
        "active_ordinary_shares": _count(market.get("active_ordinary_shares")),
        "shares_with_latest_session": _count(market.get("shares_with_latest_session")),
        "latest_session_coverage_pct": _percentage(
            market.get("latest_session_coverage_pct")
        ),
        "latest_price_date": market.get("latest_price_date"),
        "latest_index_date": index.get("latest_date"),
        "signal_snapshot_count": _count(signals.get("snapshot_count")),
        "buy_trigger_count": _count(signals.get("buy_trigger_count")),
        "sell_trigger_count": _count(signals.get("sell_trigger_count")),
        "source_import_status": str(source.get("status") or "unavailable"),
        "source_import_complete": source.get("import_complete") is True,
        "import_batch_count": _count(source.get("batch_count")),
        "successful_import_batches": _count(source.get("successful_batches")),
        "failed_import_batches": _count(source.get("failed_batches")),
        "source_status_counts": _mapping(source.get("status_counts")),
        "latest_run_job_type": latest_run.get("job_type"),
        "latest_run_status": latest_run.get("status"),
        "latest_scan_coverage_pct": (
            _percentage(latest_run.get("scan_coverage_pct")) if is_scan else None
        ),
        "latest_scan_snapshot_coverage_pct": (
            _percentage(latest_run.get("snapshot_coverage_pct")) if is_scan else None
        ),
        "latest_scan_failure_count": (
            _count(latest_run.get("analysis_failure_count")) if is_scan else None
        ),
        "latest_session_gaps": gaps,
    }


def build_forward_performance_rows(horizons: Any) -> list[dict[str, Any]]:
    """Create a dashboard scorecard without treating pending outcomes as zero returns."""
    if not isinstance(horizons, dict):
        return []

    rows: list[dict[str, Any]] = []
    for horizon in FORWARD_HORIZONS:
        result = _mapping(horizons.get(str(horizon)))
        buy = _mapping(result.get("buy"))
        sell = _mapping(result.get("sell"))
        rows.append(
            {
                "Horizon (sessions)": horizon,
                "BUY completed samples": _count(buy.get("samples")),
                "BUY pending": _count(buy.get("pending_samples")),
                "BUY price-gap review": _count(buy.get("review_required_samples")),
                "BUY unavailable": _count(buy.get("unavailable_samples")),
                "BUY not recorded": _count(buy.get("not_recorded_samples")),
                "BUY avg. gross return (%)": buy.get("average_gross_return_pct"),
                "BUY avg. net return (%)": buy.get("average_net_return_pct"),
                "BUY net positive rate (%)": buy.get("net_positive_return_rate_pct"),
                "BUY net samples": _count(buy.get("net_samples")),
                "BUY avg. modeled fees (NPR)": buy.get("average_total_fees_npr"),
                "BUY positive rate (%)": buy.get("positive_return_rate_pct"),
                "SELL completed samples": _count(sell.get("samples")),
                "SELL pending": _count(sell.get("pending_samples")),
                "SELL price-gap review": _count(sell.get("review_required_samples")),
                "SELL unavailable": _count(sell.get("unavailable_samples")),
                "SELL not recorded": _count(sell.get("not_recorded_samples")),
                "SELL avg. subsequent hold return (%)": sell.get(
                    "average_subsequent_holding_return_pct"
                ),
                "SELL avg. net exit advantage (%)": sell.get(
                    "average_sell_now_advantage_pct_of_reference"
                ),
                "SELL avg. net exit advantage (NPR)": sell.get(
                    "average_sell_now_advantage_npr"
                ),
                "SELL net favorable exit rate (%)": sell.get("net_favorable_exit_rate_pct"),
                "SELL net comparison samples": _count(sell.get("net_comparison_samples")),
                "SELL favorable exit rate (%)": sell.get("favorable_exit_rate_pct"),
            }
        )
    return rows


def build_signal_ledger_rows(history_rows: Any) -> list[dict[str, Any]]:
    """Format persisted signal snapshots with explicit states and values for 1/5/10/20."""
    if not isinstance(history_rows, list):
        return []

    rows: list[dict[str, Any]] = []
    for item in history_rows:
        if not isinstance(item, dict):
            continue
        performance = _mapping(item.get("forward_performance"))
        outcomes = _mapping(performance.get("outcomes"))
        row: dict[str, Any] = {
            "Signal date": item.get("date"),
            "Recorded at": item.get("recorded_at"),
            "Last updated": item.get("updated_at"),
            "Symbol": item.get("symbol"),
            "Company": item.get("name"),
            "Signal": item.get("signal"),
            "BUY score": item.get("buy_score"),
            "SELL score": item.get("sell_score"),
            "Price at trigger": item.get("price_at_signal"),
        }
        is_buy = item.get("signal") == "BUY_TRIGGER"
        for horizon in FORWARD_HORIZONS:
            outcome = _mapping(outcomes.get(str(horizon)))
            status = outcome.get("status") or "not_recorded"
            key = "gross_return_pct" if is_buy else "holding_return_pct"
            value = outcome.get(key) if status == "complete" else None
            net_value_key = (
                "net_return_pct"
                if is_buy
                else "sell_now_advantage_pct_of_reference"
            )
            net_value = (
                outcome.get(net_value_key)
                if status == "complete" and outcome.get("net_status") == "complete"
                else None
            )
            row[f"{horizon}-session status"] = status
            # Keep the legacy test column gross for backwards compatibility.
            row[f"{horizon}-session test (%)"] = (
                value if isinstance(value, int | float) else None
            )
            net_column = (
                f"{horizon}-session net return (%)"
                if is_buy
                else f"{horizon}-session net exit advantage (%)"
            )
            row[net_column] = (
                net_value if isinstance(net_value, int | float) else None
            )

        gap_events = performance.get("flagged_price_gaps", [])
        if not isinstance(gap_events, list):
            gap_events = []
        row["Price-gap review"] = ", ".join(
            f"{gap.get('date')}: {gap.get('change_pct'):+.2f}%"
            for gap in gap_events
            if isinstance(gap, dict)
            and isinstance(gap.get("change_pct"), int | float)
        )
        row["Reason"] = item.get("signal_reason")
        rows.append(row)
    return rows
