"""Pure formatting helpers for the persisted multi-horizon signal test ledger."""

from __future__ import annotations

from typing import Any

FORWARD_HORIZONS = (1, 5, 10, 20)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError, OverflowError):
        return 0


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
                "BUY positive rate (%)": buy.get("positive_return_rate_pct"),
                "SELL completed samples": _count(sell.get("samples")),
                "SELL pending": _count(sell.get("pending_samples")),
                "SELL price-gap review": _count(sell.get("review_required_samples")),
                "SELL unavailable": _count(sell.get("unavailable_samples")),
                "SELL not recorded": _count(sell.get("not_recorded_samples")),
                "SELL avg. subsequent hold return (%)": sell.get(
                    "average_subsequent_holding_return_pct"
                ),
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
            row[f"{horizon}-session status"] = status
            row[f"{horizon}-session test (%)"] = (
                value if isinstance(value, int | float) else None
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
