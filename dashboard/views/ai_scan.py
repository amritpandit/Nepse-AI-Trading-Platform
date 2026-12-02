"""Dedicated AI BUY/SELL scan, persistent signal ledger and forward-test view."""
from __future__ import annotations

import pandas as pd
import requests
import streamlit as st

from common import API_BASE, auth_headers
from forward_performance import (
    build_forward_performance_rows,
    build_pipeline_health_summary,
    build_signal_ledger_rows,
)


def render_ai_signal_centre() -> None:
    # The authenticated scan action persists the current universe snapshot and
    # refreshes the outcome ledger. Repeated scans for the same stock/session
    # update the same record rather than creating duplicate rows.
    st.subheader("🎯 AI BUY / SELL Signal Centre")
    st.caption(
        "Explainable daily research signals from sector-stock-score-v1. "
        "Pressing the scan button records the full eligible ordinary-share universe "
        "and updates forward tests. Scores are evidence points, not probabilities of profit. "
        "SELL is an exit/reduce review for an existing holding, never a short-sale instruction."
    )

    scan_limit = st.selectbox(
        "Number of prioritized results",
        options=[20, 50, 100, 200],
        index=2,
        key="ai_scan_signal_limit",
    )
    if st.button("Run & Record AI Stock Scan", type="primary", key="ai_scan_run_ai_scan"):
        if not st.session_state.get("auth_token"):
            st.error("Please sign in from the sidebar before recording BUY/SELL triggers.")
        else:
            with st.spinner(
                "Scanning all eligible ordinary shares, saving signal snapshots and "
                "refreshing 1/5/10/20-session forward outcomes…"
            ):
                try:
                    response = requests.post(
                        f"{API_BASE}/research/signals/refresh",
                        params={"limit": 300},
                        headers=auth_headers(),
                        timeout=180,
                    )
                    response.raise_for_status()
                    scan_payload = response.json()
                    if not isinstance(scan_payload, dict):
                        st.error("The research API returned an unexpected response.")
                    else:
                        st.session_state["ai_scan_payload"] = scan_payload
                except requests.RequestException as exc:
                    st.error(f"AI stock scan or ledger update failed: {exc}")

    scan_payload = st.session_state.get("ai_scan_payload")
    if isinstance(scan_payload, dict):
        scan_rows = scan_payload.get("signals", [])
        scan_rows = scan_rows if isinstance(scan_rows, list) else []
        scan_summary = scan_payload.get("market_context", {})
        scan_summary = scan_summary if isinstance(scan_summary, dict) else {}

        st.caption(
            f"Latest analyzed session: {scan_payload.get('as_of') or 'not available'} · "
            f"Eligible stocks analyzed: {scan_payload.get('stocks_analyzed', 0):,} · "
            f"Signal snapshots upserted: {scan_payload.get('snapshots_saved', 0):,} · "
            f"BUY triggers recorded: {scan_payload.get('buy_triggers_recorded', 0):,} · "
            f"SELL triggers recorded: {scan_payload.get('sell_triggers_recorded', 0):,} · "
            f"NEPSE regime: {str(scan_summary.get('regime', 'unavailable')).upper()}"
        )

        signal_counts = {
            name: sum(1 for item in scan_rows if item.get("signal") == name)
            for name in ("BUY_TRIGGER", "SELL_TRIGGER", "WATCH", "STALE_DATA", "HOLD")
        }
        summary_cols = st.columns(5)
        summary_cols[0].metric("BUY triggers", signal_counts["BUY_TRIGGER"])
        summary_cols[1].metric("SELL reviews", signal_counts["SELL_TRIGGER"])
        summary_cols[2].metric("Watch", signal_counts["WATCH"])
        summary_cols[3].metric("Stale data", signal_counts["STALE_DATA"])
        summary_cols[4].metric("Hold", signal_counts["HOLD"])

        signal_filter = st.selectbox(
            "Filter signal type",
            options=["ALL", "BUY_TRIGGER", "SELL_TRIGGER", "WATCH", "STALE_DATA", "HOLD"],
            key="market_overview_signal_filter",
        )
        filtered_scan = (
            scan_rows
            if signal_filter == "ALL"
            else [item for item in scan_rows if item.get("signal") == signal_filter]
        )[: int(scan_limit)]
        signal_table_rows = [
            {
                "Symbol": item.get("symbol"),
                "Company": item.get("name"),
                "Sector": item.get("sector"),
                "Signal": item.get("signal"),
                "BUY / 100": item.get("buy_score"),
                "SELL / 100": item.get("sell_score"),
                "BUY − SELL": item.get("score_margin"),
                "As of": item.get("as_of"),
                "Close (NPR)": (item.get("indicators") or {}).get("close"),
                "Stop reference": item.get("reference_stop_level"),
                "Target reference": item.get("reference_target_level"),
                "Data": (item.get("data_freshness") or {}).get("status"),
                "Reason": item.get("signal_reason"),
            }
            for item in filtered_scan
            if isinstance(item, dict)
        ]
        st.dataframe(
            pd.DataFrame(signal_table_rows),
            width="stretch",
            hide_index=True,
            height=480,
        )
        if scan_payload.get("data_disclaimer"):
            st.caption(str(scan_payload["data_disclaimer"]))
        st.caption(
            "Only BUY_TRIGGER / SELL_TRIGGER rows passed the model's explicit evidence thresholds "
            "and confirmation gates. WATCH/HOLD rows are not trade instructions. For factor-by-factor "
            "evidence, candlestick charts, MACD/RSI/ADX and SMC overlays, open Sector & Stock Research "
            "or Technical Analysis from the navigation menu."
        )
    else:
        st.info(
            "Sign in and run the scan to save the current BUY/SELL trigger snapshots, "
            "their supporting evidence and forward-performance test records."
        )

    st.divider()
    st.subheader("📚 Signal Ledger & Strategy Test Results")
    st.caption(
        "Gross price returns remain visible beside fee-aware estimates. BUY net outcomes use "
        "a hypothetical NPR 100,000 whole-share ticket, 5 bps slippage per side, and modeled "
        "Nepal broker commission, SEBON and DP charges. SELL net outcomes compare estimated "
        "proceeds from exiting at the next session open with selling at the horizon close. "
        "These are counterfactual research estimates, not fills; tax, dividends, liquidity and "
        "unverified corporate actions are excluded. Review flagged price gaps."
    )
    try:
        performance_response = requests.get(
            f"{API_BASE}/research/signals/performance",
            params={"limit": 10000},
            timeout=30,
        )
        performance_response.raise_for_status()
        performance_payload = performance_response.json()
        horizon_payload = (
            performance_payload.get("horizons", {})
            if isinstance(performance_payload, dict)
            else {}
        )
        performance_rows = build_forward_performance_rows(horizon_payload)
        if performance_rows:
            st.dataframe(
                pd.DataFrame(performance_rows),
                use_container_width=True,
                hide_index=True,
            )
            st.caption(
                "Completed samples contain numeric forward returns. Pending outcomes are "
                "waiting for future trading sessions; unavailable outcomes lack usable bars; "
                "price-gap reviews are quarantined from the return averages. These states are "
                "not zero returns."
            )
        if isinstance(performance_payload, dict):
            st.caption(
                f"BUY records: {performance_payload.get('buy_trigger_count', 0):,} · "
                f"SELL records: {performance_payload.get('sell_trigger_count', 0):,} · "
                f"Scorecard records reviewed: {performance_payload.get('records_included', 0):,} · "
                f"Model: {performance_payload.get('model_version', 'unavailable')}"
            )

        history_response = requests.get(
            f"{API_BASE}/research/signals/history",
            params={"limit": 10000, "triggers_only": True},
            timeout=30,
        )
        history_response.raise_for_status()
        history_payload = history_response.json()
        history_rows = history_payload.get("signals", []) if isinstance(history_payload, dict) else []
        ledger_display = build_signal_ledger_rows(history_rows)
        if ledger_display:
            ledger_df = pd.DataFrame(ledger_display)
            st.dataframe(
                ledger_df,
                use_container_width=True,
                hide_index=True,
                height=360,
            )
            st.download_button(
                "📥 Export signal ledger (CSV)",
                data=ledger_df.to_csv(index=False).encode("utf-8"),
                file_name="nepse_signal_ledger.csv",
                mime="text/csv",
                key="signal_ledger_export",
            )
        else:
            st.info("No persisted signal snapshots yet. Sign in and run the AI scan to begin the ledger.")
    except requests.RequestException as exc:
        st.warning(f"Signal history/performance is temporarily unavailable: {exc}")

    st.divider()


def _render_pipeline_readiness() -> None:
    """Show live market-data coverage and the most recent automated scan health."""
    st.subheader("📊 Market data & automation readiness")
    try:
        response = requests.get(
            f"{API_BASE}/research/automation/overview",
            timeout=45,
        )
        response.raise_for_status()
        summary = build_pipeline_health_summary(response.json())
    except (requests.RequestException, ValueError) as exc:
        st.warning(f"Market-data readiness is temporarily unavailable: {exc}")
        return

    eligible = summary["active_ordinary_shares"]
    latest_covered = summary["shares_with_latest_session"]
    latest_coverage = summary["latest_session_coverage_pct"]
    latest_run_type = summary["latest_run_job_type"] or "unavailable"
    latest_run_status = summary["latest_run_status"] or "unavailable"
    scan_coverage = summary["latest_scan_coverage_pct"]
    scan_coverage_label = (
        f"{scan_coverage:.2f}%" if scan_coverage is not None else "N/A"
    )
    import_batches = (
        f"{summary['successful_import_batches']:,}/"
        f"{summary['import_batch_count']:,}"
    )
    coverage_label = (
        f"{latest_covered:,}/{eligible:,}"
        if eligible
        else "N/A"
    )
    if latest_coverage is not None:
        coverage_label = f"{coverage_label} · {latest_coverage:.2f}%"

    first_row = st.columns(4)
    first_row[0].metric("Eligible ordinary shares", f"{eligible:,}")
    first_row[1].metric("Latest-session price coverage", coverage_label)
    first_row[2].metric("Latest price date", summary["latest_price_date"] or "N/A")
    first_row[3].metric("NEPSE Index date", summary["latest_index_date"] or "N/A")

    second_row = st.columns(4)
    import_status = summary["source_import_status"].upper()
    second_row[0].metric("Source archive", import_status)
    second_row[1].metric("Successful import batches", import_batches)
    second_row[2].metric(
        "Latest full-universe scan",
        scan_coverage_label,
        delta=f"{latest_run_status.upper()} · {latest_run_type}",
    )
    second_row[3].metric(
        "Persisted signals",
        f"{summary['signal_snapshot_count']:,}",
        delta=(
            f"{summary['buy_trigger_count']:,} BUY · "
            f"{summary['sell_trigger_count']:,} SELL"
        ),
    )

    if not summary["source_import_complete"]:
        st.warning(
            "Source archive reconciliation is incomplete. Review the automated "
            "pipeline history and the source diagnostics before relying on scan results."
        )
    elif summary["failed_import_batches"]:
        st.warning(
            f"{summary['failed_import_batches']:,} source import batch(es) failed "
            "in the latest audited workflow."
        )
    if summary["latest_scan_failure_count"]:
        st.warning(
            f"The latest scan reported {summary['latest_scan_failure_count']:,} "
            "per-symbol analysis failure(s)."
        )

    gaps = summary["latest_session_gaps"]
    if gaps:
        with st.expander(
            f"Symbols without a price bar on the latest session ({len(gaps)})"
        ):
            gap_frame = pd.DataFrame(
                [
                    {
                        "Symbol": row.get("symbol"),
                        "Company": row.get("name"),
                        "Sector": row.get("sector"),
                        "Last stored price date": row.get("last_price_date"),
                    }
                    for row in gaps
                ]
            )
            st.dataframe(gap_frame, use_container_width=True, hide_index=True)
            st.caption(
                "A missing bar on the latest archive date may reflect no trade in that "
                "session, especially for illiquid securities; it is not automatically "
                "evidence of an import failure."
            )


def page_ai_scan() -> None:
    """Top-level AI scan workspace."""
    st.header("🎯 AI Stock Scan & Forward Testing")
    st.caption(
        "Run an explainable research scan across the eligible ordinary-share universe, "
        "record BUY/SELL triggers, and monitor 1/5/10/20-session forward outcomes."
    )
    _render_pipeline_readiness()
    st.subheader("⚙️ Automated pipeline history")
    try:
        automation_response = requests.get(
            f"{API_BASE}/research/automation/history",
            params={"limit": 50},
            timeout=30,
        )
        automation_response.raise_for_status()
        automation_payload = automation_response.json()
        automation_runs = (
            automation_payload.get("runs", [])
            if isinstance(automation_payload, dict)
            else []
        )
        automation_rows = []
        for run in automation_runs if isinstance(automation_runs, list) else []:
            if not isinstance(run, dict):
                continue
            summary = run.get("summary")
            summary = summary if isinstance(summary, dict) else {}
            signal_counts = summary.get("signal_counts")
            signal_counts = signal_counts if isinstance(signal_counts, dict) else {}
            automation_rows.append(
                {
                    "Started (UTC)": run.get("started_at"),
                    "Job": run.get("job_type"),
                    "Status": run.get("status"),
                    "Workflow run": run.get("run_key"),
                    "Batch offset": run.get("batch_offset"),
                    "Symbols": summary.get("symbols_succeeded", summary.get("stocks_analyzed")),
                    "Rows processed": run.get("records_processed"),
                    "Inserted": run.get("records_inserted"),
                    "Updated": run.get("records_updated"),
                    "Snapshots saved": summary.get("snapshots_saved"),
                    "BUY": signal_counts.get("BUY_TRIGGER"),
                    "SELL": signal_counts.get("SELL_TRIGGER"),
                    "Failure category": run.get("error_category"),
                }
            )
        if automation_rows:
            latest = automation_rows[0]
            status_col, time_col, job_col = st.columns(3)
            status_col.metric("Latest automation status", str(latest.get("Status", "unknown")).upper())
            time_col.metric("Latest job (UTC)", str(latest.get("Started (UTC)") or "N/A"))
            job_col.metric("Latest job type", str(latest.get("Job") or "N/A"))
            automation_df = pd.DataFrame(automation_rows)
            st.dataframe(
                automation_df,
                use_container_width=True,
                hide_index=True,
                height=260,
            )
            st.download_button(
                "📥 Export automation run history (CSV)",
                data=automation_df.to_csv(index=False).encode("utf-8"),
                file_name="nepse_automation_run_history.csv",
                mime="text/csv",
                key="automation_run_history_export",
            )
        else:
            st.info(
                "No automated import or scan run has been recorded yet. "
                "The first successful scheduled or deliberately triggered cycle will appear here."
            )
    except (requests.RequestException, ValueError) as exc:
        st.warning(f"Automation history is temporarily unavailable: {exc}")

    render_ai_signal_centre()
