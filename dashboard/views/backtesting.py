from __future__ import annotations

import datetime as dt
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from common import (
    _csv_bytes,
    _extract_backtest_components,
    _format_currency,
    _format_percentage,
    _json_bytes,
    _plotly_json,
    _safe_dict,
    _safe_float,
    _safe_int,
    _safe_list,
    _strategy_label,
    _valid_strategies,
    compare_benchmark,
    load_backtest_history,
    load_backtest_ledger,
    load_backtest_readiness,
    load_strategies,
    load_strategy_evaluations,
    render_table,
    run_backtest,
    run_strategy_evaluation,
)


def _render_backtest_ledger(ledger: dict[str, Any], key_prefix: str) -> None:
    """Render the persisted fill/lot ledger and equity-to-P&L reconciliation."""
    summary = _safe_dict(ledger.get("summary"))
    st.caption(
        f"Saved backtest #{ledger.get('backtest_id')} · "
        f"as of {summary.get('latest_snapshot_date') or 'no portfolio snapshots'} · "
        f"Fee model: {summary.get('fee_model_version') or 'legacy/unknown'}"
    )

    columns = st.columns(4)
    columns[0].metric(
        "Realized Net P&L",
        _format_currency(_safe_float(summary.get("realized_net_pnl"))),
        help="FIFO-matched closed lots after allocated entry and exit transaction costs.",
    )
    columns[1].metric(
        "Unrealized Net P&L",
        _format_currency(_safe_float(summary.get("unrealized_net_pnl"))),
        help="Open inventory marked to the latest saved snapshot, less remaining entry fees.",
    )
    columns[2].metric(
        "Total Transaction Costs",
        _format_currency(_safe_float(summary.get("total_transaction_costs"))),
        help="All persisted BUY and SELL transaction costs in this backtest.",
    )
    columns[3].metric(
        "Closed / Open Lots",
        f"{_safe_int(summary.get('closed_lots'))} / {_safe_int(summary.get('open_lots'))}",
        help="FIFO-matched closed lot slices and remaining open inventory lots.",
    )

    unmatched = _safe_float(summary.get("unmatched_sell_quantity"))
    if unmatched > 0:
        st.warning(
            f"Ledger review required: {_safe_int(unmatched)} SELL shares did not match an earlier BUY fill."
        )

    symbol_rows = _safe_list(ledger.get("symbol_attribution"))
    st.subheader("Contribution by Stock")
    if symbol_rows:
        symbol_columns = [
            "symbol",
            "closed_lots",
            "closed_quantity",
            "realized_net_pnl",
            "unrealized_net_pnl",
            "open_quantity",
            "remaining_entry_fees",
        ]
        symbol_frame = pd.DataFrame(symbol_rows)
        symbol_frame = symbol_frame[
            [column for column in symbol_columns if column in symbol_frame.columns]
        ].rename(
            columns={
                "symbol": "Symbol",
                "closed_lots": "Closed lots",
                "closed_quantity": "Closed shares",
                "realized_net_pnl": "Realized net P&L (Rs.)",
                "unrealized_net_pnl": "Unrealized net P&L (Rs.)",
                "open_quantity": "Open shares",
                "remaining_entry_fees": "Unallocated entry fees (Rs.)",
            }
        )
        render_table(
            symbol_frame,
            key=f"{key_prefix}_symbols",
            name=f"backtest_{ledger.get('backtest_id')}_symbol_attribution",
            height=240,
        )
    else:
        st.info("No executed stock fills are saved for this backtest.")

    st.subheader("FIFO Closed Lots")
    closed_rows = _safe_list(ledger.get("closed_lots"))
    closed_columns = [
        "symbol",
        "entry_date",
        "exit_date",
        "quantity",
        "entry_price",
        "exit_price",
        "gross_pnl",
        "entry_fee",
        "exit_fee",
        "net_pnl",
        "net_return_pct",
        "result",
    ]
    if closed_rows:
        closed_frame = pd.DataFrame(closed_rows)
        closed_frame = closed_frame[
            [column for column in closed_columns if column in closed_frame.columns]
        ].rename(
            columns={
                "symbol": "Symbol",
                "entry_date": "Entry date",
                "exit_date": "Exit date",
                "quantity": "Matched shares",
                "entry_price": "Entry price",
                "exit_price": "Exit price",
                "gross_pnl": "Gross P&L (Rs.)",
                "entry_fee": "Entry fee (Rs.)",
                "exit_fee": "Exit fee (Rs.)",
                "net_pnl": "Net P&L (Rs.)",
                "net_return_pct": "Net return",
                "result": "Result",
            }
        )
        render_table(
            closed_frame,
            key=f"{key_prefix}_closed",
            name=f"backtest_{ledger.get('backtest_id')}_closed_lots",
            height=320,
        )
    else:
        st.info("No SELL fills have closed a FIFO lot yet.")

    st.subheader("Open Inventory")
    open_rows = _safe_list(ledger.get("open_lots"))
    if open_rows:
        open_frame = pd.DataFrame(open_rows)
        render_table(
            open_frame,
            key=f"{key_prefix}_open",
            name=f"backtest_{ledger.get('backtest_id')}_open_lots",
            height=240,
        )
    else:
        st.info("No open lots remain at the latest saved snapshot.")

    st.subheader("Daily Portfolio P&L Attribution")
    daily_rows = _safe_list(ledger.get("daily_attribution"))
    if daily_rows:
        daily_frame = pd.DataFrame(daily_rows)
        if "date" in daily_frame.columns:
            daily_frame["date"] = pd.to_datetime(daily_frame["date"])
            daily_frame = daily_frame.sort_values("date")
            fig = go.Figure()
            fig.add_trace(
                go.Scatter(
                    x=daily_frame["date"],
                    y=daily_frame["equity"],
                    mode="lines",
                    name="Portfolio equity",
                )
            )
            fig.update_layout(
                title="Saved portfolio equity",
                xaxis_title="NEPSE session",
                yaxis_title="Equity (Rs.)",
                hovermode="x unified",
            )
            st.plotly_chart(fig, use_container_width=True)
        review_count = sum(
            1 for row in daily_rows if row.get("reconciliation_status") != "balanced"
        )
        if review_count:
            st.warning(
                f"{review_count} session(s) have P&L-to-equity differences above Rs.0.05. "
                "Review missing fills, snapshots or legacy fee metadata."
            )
        else:
            st.success(
                f"Daily attribution reconciles to equity changes within Rs.0.05 "
                f"for all {_safe_int(ledger.get('daily_attribution_total'))} saved session(s) shown."
            )
        daily_columns = [
            "date",
            "equity",
            "cash",
            "positions_value",
            "realized_net_pnl",
            "unrealized_net_pnl",
            "attributed_net_pnl",
            "equity_change",
            "reconciliation_difference",
            "reconciliation_status",
        ]
        daily_frame = daily_frame[
            [column for column in daily_columns if column in daily_frame.columns]
        ].rename(
            columns={
                "date": "Date",
                "equity": "Equity (Rs.)",
                "cash": "Cash (Rs.)",
                "positions_value": "Holdings (Rs.)",
                "realized_net_pnl": "Realized net P&L (Rs.)",
                "unrealized_net_pnl": "Unrealized net P&L (Rs.)",
                "attributed_net_pnl": "Attributed net P&L (Rs.)",
                "equity_change": "Equity change (Rs.)",
                "reconciliation_difference": "Reconciliation difference (Rs.)",
                "reconciliation_status": "Reconciliation",
            }
        )
        render_table(
            daily_frame,
            key=f"{key_prefix}_daily",
            name=f"backtest_{ledger.get('backtest_id')}_daily_attribution",
            height=320,
        )
    else:
        st.info("No daily portfolio snapshots are saved for this run.")
    pagination = _safe_dict(ledger.get("pagination"))
    if pagination.get("daily_attribution_truncated"):
        st.caption(
            f"Showing the latest {_safe_int(pagination.get('snapshot_limit'))} snapshots. "
            "The API retains the total session count for longer historical runs."
        )
    if pagination.get("has_more_fills") or pagination.get("has_more_closed_lots"):
        st.caption(
            "This ledger page is partial. Increase the API limit or offset to inspect older fills and closed lots."
        )


def page_backtesting():
    """Backtest execution and results visualization."""  # type: ignore[annotation-unchecked]

    st.header("🧪 Backtest & Analysis")

    strategies = _valid_strategies(load_strategies())
    saved_backtests = load_backtest_history(limit=50)

    with st.expander("🗂️ Saved Portfolio Backtests", expanded=False):
        if saved_backtests:
            history_columns = [
                "id",
                "strategy_name",
                "strategy_version",
                "created_at",
                "start_date",
                "end_date",
                "final_equity",
                "net_profit",
                "total_return",
                "max_drawdown",
                "trade_fills",
            ]
            history_frame = pd.DataFrame(saved_backtests)
            history_frame = history_frame[
                [column for column in history_columns if column in history_frame.columns]
            ].rename(
                columns={
                    "id": "Backtest ID",
                    "strategy_name": "Strategy",
                    "strategy_version": "Version",
                    "created_at": "Created",
                    "start_date": "From",
                    "end_date": "To",
                    "final_equity": "Final equity (Rs.)",
                    "net_profit": "Net profit (Rs.)",
                    "total_return": "Return",
                    "max_drawdown": "Max drawdown",
                    "trade_fills": "Fills",
                }
            )
            render_table(
                history_frame,
                key="saved_backtest_history",
                name="saved_backtest_history",
                height=260,
            )
            saved_ids = [
                _safe_int(item.get("id"), -1)
                for item in saved_backtests
                if _safe_int(item.get("id"), -1) > 0
            ]
            selected_saved_id = st.selectbox(
                "Open a saved backtest ledger",
                options=saved_ids,
                format_func=lambda value: next(
                    (
                        f"#{value} · {item.get('strategy_name', 'Strategy')} · "
                        f"{item.get('created_at', '')}"
                        for item in saved_backtests
                        if _safe_int(item.get("id"), -1) == value
                    ),
                    f"Backtest #{value}",
                ),
                key="saved_backtest_ledger_id",
            )
            if st.button("Load saved FIFO ledger", key="saved_backtest_ledger_load"):
                loaded_ledger = load_backtest_ledger(selected_saved_id)
                if loaded_ledger:
                    st.session_state["saved_backtest_ledger"] = loaded_ledger
                    st.session_state["saved_backtest_ledger_id_loaded"] = selected_saved_id
                else:
                    st.error("Could not load this saved backtest ledger.")
            cached_ledger = st.session_state.get("saved_backtest_ledger")
            cached_ledger_id = _safe_int(
                st.session_state.get("saved_backtest_ledger_id_loaded"), -1
            )
            if isinstance(cached_ledger, dict) and cached_ledger_id == selected_saved_id:
                _render_backtest_ledger(cached_ledger, "saved_ledger")
        else:
            st.info("No saved portfolio backtests are available yet.")

    if not strategies:
        st.warning("No strategies available. Saved backtest history remains accessible above.")
        return

    strategy_ids = [_safe_int(strategy.get("id"), -1) for strategy in strategies]

    with st.expander("🏆 Strategy Performance Leaderboard", expanded=True):
        st.caption(
            "Rankings use the later chronological holdout segment, not the training "
            "segment. A strategy is rank-eligible only with at least 20 holdout sessions "
            "and 10 closed round trips."
        )
        evaluation_rows = load_strategy_evaluations(limit=50)
        if evaluation_rows:
            ranking_columns = [
                "strategy_name",
                "strategy_version",
                "quality_score",
                "sample_status",
                "holdout_return",
                "holdout_cagr",
                "holdout_max_drawdown",
                "holdout_sharpe",
                "holdout_profit_factor",
                "holdout_expectancy",
                "holdout_turnover_ratio",
                "holdout_closed_round_trips",
            ]
            ranking = pd.DataFrame(evaluation_rows)
            available_columns = [name for name in ranking_columns if name in ranking.columns]
            ranking = ranking[available_columns].rename(
                columns={
                    "strategy_name": "Strategy",
                    "strategy_version": "Version",
                    "quality_score": "Quality score / 100",
                    "sample_status": "Sample",
                    "holdout_return": "Holdout return",
                    "holdout_cagr": "Holdout CAGR",
                    "holdout_max_drawdown": "Max drawdown",
                    "holdout_sharpe": "Sharpe",
                    "holdout_profit_factor": "Profit factor",
                    "holdout_expectancy": "Expectancy (Rs.)",
                    "holdout_turnover_ratio": "Turnover / equity",
                    "holdout_closed_round_trips": "Closed round trips",
                }
            )
            st.dataframe(ranking, use_container_width=True, hide_index=True)
        else:
            st.info("No chronological holdout evaluations have been saved yet.")

    # Sidebar configuration
    st.sidebar.header("⚙️ Backtest Config")

    # Presets (§3.3): pick a risk profile to fill commission/slippage/delay; values
    # stay editable afterwards. Applied by writing the widgets' session_state keys.
    presets = {
        "Custom": {},
        "Conservative": {"bt_commission": 0.005, "bt_slippage": 10.0, "bt_exec": 2},
        "Balanced": {"bt_commission": 0.004, "bt_slippage": 5.0, "bt_exec": 1},
        "Aggressive": {"bt_commission": 0.003, "bt_slippage": 2.0, "bt_exec": 1},
    }
    for k, v in {"bt_commission": 0.005, "bt_slippage": 5.0, "bt_exec": 1}.items():
        st.session_state.setdefault(k, v)
    preset = st.sidebar.selectbox("Preset", list(presets), key="bt_preset")
    if preset == "Custom":
        st.session_state["_bt_applied"] = None
    elif st.session_state.get("_bt_applied") != preset:
        # Type hint for mypy: st.session_state.update expects a mapping-like value.
        st.session_state.update(presets[preset])  # type: ignore[arg-type]

        st.session_state["_bt_applied"] = preset
    initial_capital = st.sidebar.number_input(
        "Initial Capital (Rs.)",
        value=1000000,
        step=100000,
        min_value=1,
        key="bt_capital",
        help="Starting portfolio value",
    )

    fee_model = st.sidebar.selectbox(
        "Transaction Cost Model",
        options=["Nepal effective-dated fees", "Legacy flat commission"],
        index=0,
        key="bt_fee_model",
        help=(
            "The default uses trade-date-specific broker commission, SEBON fee and "
            "DP transfer charges. Choose legacy mode only to reproduce older tests."
        ),
    )
    commission: float | None
    if fee_model == "Legacy flat commission":
        commission = float(
            st.sidebar.number_input(
                "Legacy flat commission rate",
                step=0.0001,
                min_value=0.0,
                key="bt_commission",
                help="Legacy commission-only override as a decimal (0.005 = 0.5%).",
            )
        )
    else:
        commission = None
        st.sidebar.caption(
            "Using the effective-dated Nepal fee schedule. The preset commission "
            "value is ignored; slippage and execution delay still apply."
        )

    slippage = st.sidebar.number_input(
        "Slippage (bps)",
        step=1.0,
        min_value=0.0,
        key="bt_slippage",
        help="Execution slippage in basis points",
    )

    execution_delay = st.sidebar.number_input(
        "Execution Delay (bars)",
        step=1,
        min_value=1,
        key="bt_exec",
        help="Bars to delay signal execution",
    )

    # Strategy selection
    selected_id = st.sidebar.selectbox(
        "Select Strategy",
        options=strategy_ids,
        format_func=lambda x: next(
            (_strategy_label(s) for s in strategies if _safe_int(s.get("id"), -1) == x),
            "Unknown",
        ),
        key="backtest_strategy",
    )

    # Date range
    col1, col2 = st.sidebar.columns(2)
    with col1:
        start_date = st.date_input("Start Date", value=dt.date(2020, 1, 1), key="backtest_start")
    with col2:
        end_date = st.date_input("End Date", value=dt.date.today(), key="backtest_end")

    # Benchmark settings
    st.sidebar.subheader("📊 Benchmark")
    bench_symbol = st.sidebar.text_input(
        "Benchmark Symbol", value="NABIL", help="Symbol for buy-and-hold comparison"
    )

    # Inline validation (§3.3): block the run when the date range is inverted.
    invalid_range = (
        isinstance(start_date, dt.date)
        and isinstance(end_date, dt.date)
        and (start_date >= end_date)
    )
    if invalid_range:
        st.sidebar.error("Start date must be before end date.")

    readiness_requested = st.sidebar.button(
        "🔎 Check Data Readiness",
        use_container_width=True,
        disabled=invalid_range,
        help="Checks persisted price, feature, NEPSE benchmark and data-trust coverage. This check is read-only.",
    )
    readiness_strategy_id = _safe_int(selected_id, -1)
    readiness_start = start_date.isoformat() if isinstance(start_date, dt.date) else str(start_date)
    readiness_end = end_date.isoformat() if isinstance(end_date, dt.date) else str(end_date)
    readiness_key = (readiness_strategy_id, readiness_start, readiness_end)

    if readiness_requested and readiness_strategy_id > 0:
        with st.spinner("Checking persisted research inputs..."):
            readiness_result = load_backtest_readiness(
                readiness_strategy_id,
                readiness_start,
                readiness_end,
            )
        st.session_state["backtest_readiness_result"] = {
            "key": readiness_key,
            "result": readiness_result,
        }

    cached_readiness = st.session_state.get("backtest_readiness_result")
    if isinstance(cached_readiness, dict) and cached_readiness.get("key") == readiness_key:
        readiness = _safe_dict(cached_readiness.get("result"))
        with st.expander("🧭 Backtest Data Readiness", expanded=not readiness.get("ready", False)):
            if readiness.get("request_error"):
                st.error(
                    f"Could not retrieve readiness diagnostics "
                    f"(HTTP {readiness.get('http_status', 'network error')}): "
                    f"{readiness.get('request_error')}"
                )
            else:
                checks = _safe_dict(readiness.get("checks"))
                if readiness.get("ready") is True:
                    st.success(
                        "Minimum input checks passed. This confirms data availability, "
                        "not strategy profitability or a guaranteed signal success rate."
                    )
                else:
                    st.warning(
                        "Backtest is not ready. The API will not save a run until the "
                        "reported data-quality and feature-coverage blockers are resolved."
                    )

                check_columns = st.columns(4)
                check_columns[0].metric(
                    "NEPSE sessions",
                    _safe_int(checks.get("benchmark_sessions")),
                )
                check_columns[1].metric(
                    "Global data mode",
                    str(checks.get("system_mode") or "Unknown"),
                )
                check_columns[2].metric(
                    "Symbols ready",
                    f"{_safe_int(checks.get('symbols_ready'))}/"
                    f"{_safe_int(checks.get('symbols_requested'))}",
                )
                check_columns[3].metric(
                    "Unsafe stocks",
                    f"{_safe_int(checks.get('unsafe_stocks'))}/"
                    f"{_safe_int(checks.get('total_stocks'))}",
                )

                symbol_results = _safe_list(readiness.get("symbols"))
                if symbol_results:
                    symbol_frame = pd.DataFrame(symbol_results)
                    visible = [
                        "symbol",
                        "price_dates",
                        "feature_dates",
                        "feature_coverage_pct",
                        "ready",
                        "blockers",
                    ]
                    symbol_frame = symbol_frame[
                        [column for column in visible if column in symbol_frame.columns]
                    ].rename(
                        columns={
                            "symbol": "Symbol",
                            "price_dates": "Price dates",
                            "feature_dates": "Feature dates",
                            "feature_coverage_pct": "Feature coverage (%)",
                            "ready": "Ready",
                            "blockers": "Blockers",
                        }
                    )
                    render_table(
                        symbol_frame,
                        key="backtest_readiness_symbols",
                        name="backtest_readiness_symbols",
                        height=260,
                    )

                for blocker in _safe_list(readiness.get("blockers")):
                    st.error(str(blocker))
                for warning in _safe_list(readiness.get("warnings")):
                    st.warning(str(warning))

    # Run backtest
    run_button = st.sidebar.button(
        "🚀 Run Backtest", use_container_width=True, disabled=invalid_range
    )
    evaluate_button = st.sidebar.button(
        "🧪 Run 70/30 Holdout Evaluation",
        use_container_width=True,
        disabled=invalid_range,
        help="Runs the saved strategy rules unchanged on a later chronological holdout period.",
    )

    if evaluate_button:
        selected_id_int = _safe_int(selected_id, -1)
        if selected_id_int == -1:
            st.error("Invalid strategy selection.")
        else:
            start_date_str = (
                start_date.isoformat() if isinstance(start_date, dt.date) else str(start_date)
            )
            end_date_str = (
                end_date.isoformat() if isinstance(end_date, dt.date) else str(end_date)
            )
            evaluation_payload = {
                "strategy_id": selected_id_int,
                "train_ratio": 0.70,
                "config": {
                    "start_date": start_date_str,
                    "end_date": end_date_str,
                    "initial_capital": float(initial_capital),
                    "commission_rate": commission,
                    "slippage_bps": float(slippage),
                    "execution_delay_bars": int(execution_delay),
                },
            }
            with st.spinner(
                "Running the training segment and untouched chronological holdout..."
            ):
                try:
                    evaluation = run_strategy_evaluation(evaluation_payload)
                    st.session_state["last_strategy_evaluation"] = evaluation
                except Exception as exc:
                    st.error(f"Holdout evaluation failed: {exc}")
                    evaluation = {}

            if evaluation:
                holdout = _safe_dict(evaluation.get("holdout"))
                holdout_metrics = _safe_dict(holdout.get("metrics"))
                st.subheader("🧪 Chronological Holdout Results")
                st.caption(
                    f"Training: {evaluation.get('train', {}).get('start_date')} to "
                    f"{evaluation.get('train', {}).get('end_date')} · "
                    f"Holdout: {holdout.get('start_date')} to {holdout.get('end_date')}"
                )
                score_col, return_col, cagr_col, dd_col = st.columns(4)
                score_col.metric(
                    "Holdout quality score",
                    f"{_safe_float(evaluation.get('quality_score')):.1f}/100",
                    help="Transparent weighted score; not a probability or forecast.",
                )
                return_col.metric(
                    "Holdout return",
                    _format_percentage(_safe_float(holdout_metrics.get("total_return")) * 100),
                )
                cagr_col.metric(
                    "Holdout CAGR",
                    _format_percentage(
                        _safe_float(holdout_metrics.get("annualized_return")) * 100
                    ),
                )
                dd_col.metric(
                    "Maximum drawdown",
                    _format_percentage(_safe_float(holdout_metrics.get("max_drawdown")) * 100),
                )
                sharpe_col, sortino_col, pf_col, trades_col = st.columns(4)
                sharpe_col.metric(
                    "Sharpe",
                    f"{_safe_float(holdout_metrics.get('sharpe_ratio')):.2f}",
                )
                sortino_col.metric(
                    "Sortino",
                    (
                        f"{_safe_float(holdout_metrics.get('sortino_ratio')):.2f}"
                        if holdout_metrics.get("sortino_ratio") is not None
                        else "N/A"
                    ),
                )
                pf_col.metric(
                    "Profit factor",
                    f"{_safe_float(holdout_metrics.get('profit_factor')):.2f}",
                )
                trades_col.metric(
                    "Closed round trips",
                    _safe_int(holdout_metrics.get("closed_round_trips")),
                )
                if evaluation.get("rank_eligible"):
                    st.success("Sample requirements met. This evaluation is eligible for ranking.")
                else:
                    st.warning(
                        "Insufficient sample for leaderboard ranking. The holdout results "
                        "are saved, but require at least 20 sessions and 10 closed round trips."
                    )
                st.caption(str(evaluation.get("interpretation", "")))

    if run_button:
        if not strategies:
            st.error("No strategies available.")
            return

        # Prepare payload
        selected_id_int = _safe_int(selected_id, -1)
        if selected_id_int == -1:
            st.error("Invalid strategy selection.")
            return

        start_date_str = (
            start_date.isoformat() if isinstance(start_date, dt.date) else str(start_date)
        )
        end_date_str = end_date.isoformat() if isinstance(end_date, dt.date) else str(end_date)

        selected_strategy = next(
            (
                strategy
                for strategy in strategies
                if _safe_int(strategy.get("id"), -1) == selected_id
            ),
            None,
        )
        if not selected_strategy:
            st.error("Selected strategy is unavailable.")
            return

        strategy_config = _safe_dict(selected_strategy.get("config"))

        payload = {
            "strategy_id": selected_id_int,
            "config": {
                "start_date": start_date_str,
                "end_date": end_date_str,
                "initial_capital": float(initial_capital),
                "commission_rate": commission,
                "slippage_bps": float(slippage),
                "execution_delay_bars": int(execution_delay),
            },
        }

        # Execute backtest
        with st.spinner("⏳ Running backtest... This may take a moment."):
            try:
                result = run_backtest(payload)
            except Exception as e:
                st.error(f"❌ Backtest failed: {e}")
                return

        # Extract results and preserve the execution-cost basis alongside performance.
        metrics, equity_curve, trades = _extract_backtest_components(result)
        engine_result = _safe_dict(result.get("metrics"))
        executed_config = _safe_dict(engine_result.get("config"))
        if executed_config:
            st.caption(
                f"Cost model: {executed_config.get('fee_model_version', 'unavailable')} · "
                f"{executed_config.get('return_basis', 'Return basis unavailable')}"
            )

        # Performance metrics
        st.subheader("📊 Performance Metrics")
        col1, col2, col3, col4 = st.columns(4)

        total_return = _safe_float(metrics.get("total_return", 0))
        col1.metric(
            "Total Return",
            _format_percentage(total_return * 100),
            help="Total percentage gain/loss",
        )

        sharpe = metrics.get("sharpe_ratio")
        col2.metric(
            "Sharpe Ratio",
            f"{sharpe:.2f}" if sharpe is not None else "N/A",
            help="Risk-adjusted return",
        )

        max_dd = _safe_float(metrics.get("max_drawdown", 0))
        col3.metric(
            "Max Drawdown", _format_percentage(max_dd * 100), help="Largest peak-to-trough decline"
        )

        win_rate = _safe_float(metrics.get("win_rate", 0))
        col4.metric("Win Rate", _format_percentage(win_rate * 100), help="% of winning trades")

        # Secondary metrics
        col5, col6, col7, col8 = st.columns(4)

        profit_factor = _safe_float(metrics.get("profit_factor", 0))
        col5.metric("Profit Factor", f"{profit_factor:.2f}", help="Gross profit / gross loss")

        expectancy = _safe_float(metrics.get("expectancy", 0))
        col6.metric("Expectancy", _format_currency(expectancy), help="Average profit per trade")

        total_trades = _safe_int(metrics.get("total_trades", 0))
        col7.metric("Total Trades", total_trades, help="Number of trades executed")

        num_winners = _safe_int(metrics.get("winning_trades", 0))
        col8.metric(
            "Winning Trades",
            num_winners,
            help=f"{(num_winners / total_trades * 100):.1f}% of trades"
            if total_trades > 0
            else "N/A",
        )

        st.subheader("Portfolio Allocation & Risk")
        allocation_cols = st.columns(3)
        average_invested = metrics.get("average_invested_pct")
        allocation_cols[0].metric(
            "Average Capital Invested",
            (
                f"{_safe_float(average_invested) * 100:.1f}%"
                if average_invested is not None
                else "N/A"
            ),
            help="Average daily marked-to-market holdings value divided by portfolio equity.",
        )
        average_cash = metrics.get("average_cash_pct")
        allocation_cols[1].metric(
            "Average Cash",
            (
                f"{_safe_float(average_cash) * 100:.1f}%"
                if average_cash is not None
                else "N/A"
            ),
            help="Average daily cash balance divided by portfolio equity.",
        )
        allocation_cols[2].metric(
            "Gross Turnover",
            f"{_safe_float(metrics.get('turnover_ratio')):.2f}x",
            help="Total BUY and SELL traded notional divided by average portfolio equity.",
        )

        risk_cols = st.columns(3)
        sortino = metrics.get("sortino_ratio")
        risk_cols[0].metric(
            "Sortino Ratio",
            f"{_safe_float(sortino):.2f}" if sortino is not None else "N/A",
            help="Annualized return divided by downside deviation; zero minimum acceptable return.",
        )
        risk_cols[1].metric(
            "Peak Concurrent Positions",
            _safe_int(metrics.get("max_open_positions_observed")),
            help="Maximum number of holdings open at the same time in the simulation.",
        )
        max_single_exposure = metrics.get("max_single_stock_exposure_pct")
        risk_cols[2].metric(
            "Peak Single-stock Exposure",
            (
                f"{_safe_float(max_single_exposure) * 100:.1f}%"
                if max_single_exposure is not None
                else "N/A"
            ),
            help="Largest marked-to-market weight of any one holding on any session.",
        )
        policy_source = str(executed_config.get("risk_policy_source", "unavailable"))
        participation = _safe_float(
            executed_config.get("max_entry_volume_participation_pct"), 10.0
        )
        st.caption(
            f"Portfolio risk policy: {policy_source.replace('_', ' ')} · "
            f"new entries capped at {participation:.0f}% of observed daily volume. "
            "Performance reflects the selected transaction-cost model and excludes capital-gains tax."
        )

        st.divider()

        fig_equity: go.Figure | None = None
        fig_drawdown: go.Figure | None = None
        fig_comparison: go.Figure | None = None
        benchmark_equity_curve: list[Any] = []

        # Equity curve visualization
        st.subheader("📈 Equity Curve")
        if equity_curve:
            df_eq = pd.DataFrame(equity_curve)
            if "date" in df_eq.columns and "equity" in df_eq.columns:
                df_eq["date"] = pd.to_datetime(df_eq["date"])
                df_eq = df_eq.sort_values("date")

                fig_equity = go.Figure()
                fig_equity.add_trace(
                    go.Scatter(
                        x=df_eq["date"],
                        y=df_eq["equity"],
                        fill="tozeroy",
                        name="Equity",
                        line=dict(color="#0EA5E9", width=2),
                        fillcolor="rgba(14, 165, 233, 0.1)",
                    )
                )
                fig_equity.update_layout(
                    title="Portfolio Equity Over Time",
                    xaxis_title="Date",
                    yaxis_title="Equity (Rs.)",
                    hovermode="x unified",
                )
                # Range slider for zoom/pan over the date axis (§3.3).
                fig_equity.update_xaxes(rangeslider_visible=True)
                st.plotly_chart(fig_equity, use_container_width=True)
        else:
            st.info("No equity curve data available.")

        # Drawdown analysis
        st.subheader("📉 Drawdown Analysis")
        if equity_curve:
            df_eq = pd.DataFrame(equity_curve)
            if "date" in df_eq.columns and "equity" in df_eq.columns:
                df_eq["date"] = pd.to_datetime(df_eq["date"])
                df_eq = df_eq.sort_values("date").set_index("date")

                rolling_max = df_eq["equity"].cummax()
                drawdown_pct = ((df_eq["equity"] - rolling_max) / rolling_max) * 100

                fig_drawdown = go.Figure()
                fig_drawdown.add_trace(
                    go.Scatter(
                        x=df_eq.index,
                        y=drawdown_pct,
                        fill="tozeroy",
                        name="Drawdown",
                        line=dict(color="#EF4444", width=2),
                        fillcolor="rgba(239, 68, 68, 0.1)",
                    )
                )
                fig_drawdown.update_layout(
                    title="Drawdown Over Time",
                    xaxis_title="Date",
                    yaxis_title="Drawdown (%)",
                    hovermode="x unified",
                    plot_bgcolor="rgba(0,0,0,0)",
                    paper_bgcolor="rgba(0,0,0,0)",
                    font=dict(color="#F8FAFC"),
                )

                st.plotly_chart(fig_drawdown, use_container_width=True)

        st.divider()

        # Reopen the persisted ledger so the visible record matches what was saved.
        st.subheader("📒 Persisted FIFO Trade Ledger")
        current_backtest_id = _safe_int(result.get("backtest_id"), -1)
        persisted_ledger = (
            load_backtest_ledger(current_backtest_id)
            if current_backtest_id > 0
            else None
        )
        if persisted_ledger:
            _render_backtest_ledger(persisted_ledger, "current_ledger")
        else:
            st.warning(
                "The persisted ledger could not be loaded. Showing the raw fills returned by the backtest."
            )
            render_table(
                pd.DataFrame(trades),
                key="bt_trades",
                name="trades",
                empty_msg="No trades executed.",
            )

        st.divider()

        # Benchmark comparison
        st.subheader("⚖️ Benchmark Comparison (Buy & Hold)")
        start_date_str = (
            start_date.isoformat() if isinstance(start_date, dt.date) else str(start_date)
        )
        end_date_str = end_date.isoformat() if isinstance(end_date, dt.date) else str(end_date)

        bench_payload = {
            "benchmark_type": "buy_and_hold",
            "start_date": start_date_str,
            "end_date": end_date_str,
            "symbol": bench_symbol,
        }

        with st.spinner("Fetching benchmark..."):
            try:
                bench = compare_benchmark(bench_payload)
            except Exception as e:
                st.warning(f"Benchmark comparison failed: {e}")
                bench = None

        bench_data = _safe_dict(bench)
        if bench_data:
            col1, col2 = st.columns(2)

            with col1:
                strategy_return = _safe_float(metrics.get("total_return", 0)) * 100
                st.metric(
                    "Strategy Return",
                    _format_percentage(strategy_return),
                    help="Total strategy performance",
                )

            with col2:
                bench_return = _safe_float(bench_data.get("period_return", 0)) * 100
                st.metric(
                    "Buy & Hold Return",
                    _format_percentage(bench_return),
                    help=f"Buy and hold {bench_symbol}",
                )

            # Compare curves
            if bench_data.get("equity_curve"):
                df_strat = pd.DataFrame(equity_curve)
                df_bench = pd.DataFrame(bench_data["equity_curve"])
                benchmark_equity_curve = _safe_list(bench_data.get("equity_curve"))

                if not df_strat.empty and not df_bench.empty:
                    df_strat["date"] = pd.to_datetime(df_strat["date"])
                    df_bench["date"] = pd.to_datetime(df_bench["date"])
                    df_strat = df_strat.sort_values("date")
                    df_bench = df_bench.sort_values("date")

                    fig_comparison = go.Figure()
                    fig_comparison.add_trace(
                        go.Scatter(
                            x=df_strat["date"],
                            y=df_strat["equity"],
                            name="Strategy",
                            line=dict(color="#0EA5E9", width=2),
                        )
                    )
                    fig_comparison.add_trace(
                        go.Scatter(
                            x=df_bench["date"],
                            y=df_bench["equity"],
                            name=f"Buy & Hold {bench_symbol}",
                            line=dict(color="#F59E0B", width=2),
                        )
                    )
                    fig_comparison.update_layout(
                        title="Strategy vs Benchmark",
                        xaxis_title="Date",
                        yaxis_title="Equity (Rs.)",
                        hovermode="x unified",
                        plot_bgcolor="rgba(0,0,0,0)",
                        paper_bgcolor="rgba(0,0,0,0)",
                        font=dict(color="#F8FAFC"),
                    )
                    st.plotly_chart(fig_comparison, use_container_width=True)

        st.divider()

        # Export options
        st.subheader("⬇️ Export Results")

        backtest_id = (
            result.get("backtest_id", "unknown") if isinstance(result, dict) else "unknown"
        )
        bundle = {
            "schema_version": "phase6.v1",
            "backtest_id": backtest_id,
            "strategy_id": selected_id_int,
            "strategy_config": strategy_config,
            "config": payload["config"],
            "metrics": metrics,
            "equity_curve": equity_curve,
            "trades": trades,
            "datasets": {
                "equity_curve": equity_curve,
                "trades": trades,
                "benchmark_equity_curve": benchmark_equity_curve,
            },
            "charts": {
                "equity_curve": _plotly_json(fig_equity),
                "drawdown": _plotly_json(fig_drawdown),
                "benchmark_comparison": _plotly_json(fig_comparison),
            },
            "exported_at": dt.datetime.utcnow().isoformat() + "Z",
        }

        st.download_button(
            label="📥 Download Full Bundle",
            data=_json_bytes(bundle),
            file_name=f"backtest_bundle_{backtest_id}.json",
            mime="application/json",
        )
        st.download_button(
            label="📥 Download Report JSON",
            data=_json_bytes(result),
            file_name=f"backtest_report_{backtest_id}.json",
            mime="application/json",
        )
        st.download_button(
            label="📥 Download Strategy Config",
            data=_json_bytes(strategy_config),
            file_name=f"strategy_config_{selected_id_int}.json",
            mime="application/json",
        )
        st.download_button(
            label="📥 Download Datasets JSON",
            data=_json_bytes(bundle["datasets"]),
            file_name=f"backtest_datasets_{backtest_id}.json",
            mime="application/json",
        )
        st.download_button(
            label="📥 Download Charts JSON",
            data=_json_bytes(bundle["charts"]),
            file_name=f"backtest_charts_{backtest_id}.json",
            mime="application/json",
        )

        col1, col2 = st.columns(2)
        with col1:
            if equity_curve:
                df_eq = pd.DataFrame(equity_curve)
                col1.download_button(
                    label="📥 Equity Curve CSV",
                    data=_csv_bytes(df_eq),
                    file_name=f"equity_{backtest_id}.csv",
                    mime="text/csv",
                )
            else:
                st.info("No equity curve data to export.")

        with col2:
            if trades:
                df_tr = pd.DataFrame(trades)
                col2.download_button(
                    label="📥 Trades CSV",
                    data=_csv_bytes(df_tr),
                    file_name=f"trades_{backtest_id}.csv",
                    mime="text/csv",
                )
            else:
                st.info("No trades to export.")

        if equity_curve:
            df_eq = pd.DataFrame(equity_curve)
            st.download_button(
                label="📥 Equity Curve HTML",
                data=df_eq.to_html(index=False, border=0, classes="equity-table").encode("utf-8"),
                file_name=f"equity_{backtest_id}.html",
                mime="text/html",
            )
        else:
            st.info("No equity curve HTML to export.")

        st.success("✅ Backtest completed successfully!")
