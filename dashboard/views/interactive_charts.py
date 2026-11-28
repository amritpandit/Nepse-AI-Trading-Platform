"""Interactive chart workspace for NEPSE daily price and indicator analysis."""
from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import plotly.io as pio
import requests
from plotly.subplots import make_subplots


OVERLAY_COLUMNS: dict[str, tuple[str, str]] = {
    "EMA 9": ("ema_9", "lines"),
    "EMA 20": ("ema_20", "lines"),
    "EMA 21": ("ema_21", "lines"),
    "EMA 50": ("ema_50", "lines"),
    "SMA 20": ("sma_20", "lines"),
    "SMA 50": ("sma_50", "lines"),
    "SMA 200": ("sma_200", "lines"),
}


def _prepare_chart_frame(payload: dict[str, Any]) -> pd.DataFrame:
    """Normalize API OHLCV bars and merge same-session canonical research overlays."""
    bars_value = payload.get("bars")
    if not isinstance(bars_value, list) or not bars_value:
        return pd.DataFrame()

    bars = pd.DataFrame(bars_value)
    required = {"date", "open", "high", "low", "close", "volume"}
    if not required.issubset(bars.columns):
        return pd.DataFrame()

    bars["date"] = pd.to_datetime(bars["date"], errors="coerce").dt.normalize()
    for column in required - {"date"}:
        bars[column] = pd.to_numeric(bars[column], errors="coerce")
    bars = (
        bars.dropna(subset=["date", "open", "high", "low", "close"])
        .drop_duplicates(subset=["date"], keep="last")
        .sort_values("date")
        .reset_index(drop=True)
    )

    research = payload.get("composite_research_model")
    if isinstance(research, dict):
        research_rows = research.get("price_history_for_chart")
        if isinstance(research_rows, list) and research_rows:
            extra = pd.DataFrame(research_rows)
            if "date" in extra:
                extra["date"] = pd.to_datetime(extra["date"], errors="coerce").dt.normalize()
                extra = extra.dropna(subset=["date"])
                extra = extra.drop(
                    columns=[
                        column
                        for column in ("open", "high", "low", "close", "volume")
                        if column in extra.columns
                    ]
                )
                if not extra.empty:
                    bars = bars.merge(extra, on="date", how="left", suffixes=("", "_research"))
                    for column in list(extra.columns):
                        if column == "date":
                            continue
                        research_column = f"{column}_research"
                        if research_column in bars:
                            current = (
                                bars[column]
                                if column in bars
                                else pd.Series(index=bars.index, dtype=float)
                            )
                            bars[column] = bars[research_column].combine_first(current)
                            bars = bars.drop(columns=[research_column])

    # Technical-analysis endpoint names and composite-research names are both
    # retained explicitly; aliases keep chart options stable across API versions.
    aliases = {
        "bb_upper": "bollinger_upper",
        "bb_lower": "bollinger_lower",
        "bb_mid": "bollinger_middle",
        "macd_hist": "macd_histogram",
        "ema_20": "ema_20",
        "ema_50": "ema_50",
    }
    for source, target in aliases.items():
        if source in bars and target not in bars:
            bars[target] = bars[source]
    return bars


def _add_smc_markers(fig: go.Figure, bars: pd.DataFrame) -> None:
    """Overlay causal SMC event markers; these are OHLC-derived proxies."""
    if "smc_structure_event" in bars:
        events = bars[bars["smc_structure_event"].notna()]
        if not events.empty:
            fig.add_trace(
                go.Scatter(
                    x=events["date"],
                    y=events["high"],
                    mode="markers+text",
                    name="BOS / CHoCH",
                    text=events["smc_structure_event"].astype(str),
                    textposition="top center",
                    marker={"symbol": "diamond", "size": 10},
                    hovertemplate="%{x|%Y-%m-%d}<br>%{text}<extra></extra>",
                ),
                row=1,
                col=1,
            )

    if "smc_liquidity_sweep" in bars:
        sweeps = bars[bars["smc_liquidity_sweep"].notna()]
        if not sweeps.empty:
            y_values = [
                float(row["low"])
                if str(row["smc_liquidity_sweep"]).upper() == "LOW"
                else float(row["high"])
                for _, row in sweeps.iterrows()
            ]
            fig.add_trace(
                go.Scatter(
                    x=sweeps["date"],
                    y=y_values,
                    mode="markers",
                    name="Liquidity sweep",
                    marker={"symbol": "x", "size": 11},
                    text=sweeps["smc_liquidity_sweep"].astype(str),
                    hovertemplate="%{x|%Y-%m-%d}<br>Sweep: %{text}<extra></extra>",
                ),
                row=1,
                col=1,
            )

    if "smc_fvg_direction" in bars:
        gaps = bars[bars["smc_fvg_direction"].notna()]
        if not gaps.empty:
            fig.add_trace(
                go.Scatter(
                    x=gaps["date"],
                    y=gaps["close"],
                    mode="markers",
                    name="FVG proxy",
                    marker={"symbol": "circle-open", "size": 9},
                    text=gaps["smc_fvg_direction"].astype(str),
                    hovertemplate="%{x|%Y-%m-%d}<br>FVG: %{text}<extra></extra>",
                ),
                row=1,
                col=1,
            )

    if {"smc_order_block_top", "smc_order_block_bottom"}.issubset(bars.columns):
        zones = bars.dropna(subset=["smc_order_block_top", "smc_order_block_bottom"])
        if not zones.empty:
            latest = zones.iloc[-1]
            fig.add_hrect(
                y0=float(min(latest["smc_order_block_bottom"], latest["smc_order_block_top"])),
                y1=float(max(latest["smc_order_block_bottom"], latest["smc_order_block_top"])),
                line_width=0,
                opacity=0.10,
                annotation_text="Latest order-block proxy",
                annotation_position="top left",
                row=1,
                col=1,
            )


def _build_chart_figure(
    bars: pd.DataFrame,
    symbol: str,
    chart_style: str,
    overlays: list[str],
    panels: list[str],
    show_smc: bool,
) -> go.Figure:
    """Build a zoomable multi-panel figure from real API observations."""
    panel_specs = {
        "MACD": ("MACD (12, 26, 9)", ["macd", "macd_signal", "macd_histogram"]),
        "RSI (14)": ("Relative Strength Index", ["rsi_14"]),
        "ADX / DI": ("Average Directional Index", ["adx_14", "plus_di_14", "minus_di_14"]),
        "Stochastic": ("Stochastic oscillator", ["stoch_k_14", "stoch_d_3"]),
        "ATR (%)": ("Average True Range · % of price", ["atr_pct"]),
        "Volume ratio": ("Volume versus 20-session average", ["volume_ratio_20d", "volume_ratio"]),
    }
    available_panels = [
        name
        for name in panels
        if name in panel_specs and any(column in bars for column in panel_specs[name][1])
    ]
    row_count = 2 + len(available_panels)
    titles = [f"{symbol} · Daily price and selected overlays", "Traded volume"]
    titles.extend(panel_specs[name][0] for name in available_panels)
    row_heights = [0.56, 0.14] + ([0.30 / len(available_panels)] * len(available_panels))
    fig = make_subplots(
        rows=row_count,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.025,
        row_heights=row_heights,
        subplot_titles=tuple(titles),
    )

    if chart_style == "Candlestick":
        fig.add_trace(
            go.Candlestick(
                x=bars["date"],
                open=bars["open"],
                high=bars["high"],
                low=bars["low"],
                close=bars["close"],
                name="OHLC",
            ),
            row=1,
            col=1,
        )
    else:
        fill = "tozeroy" if chart_style == "Area" else None
        fig.add_trace(
            go.Scatter(
                x=bars["date"],
                y=bars["close"],
                mode="lines",
                name="Close",
                fill=fill,
                line={"width": 2},
            ),
            row=1,
            col=1,
        )

    if "Bollinger Bands" in overlays and {"bollinger_upper", "bollinger_lower"}.issubset(bars.columns):
        if bars["bollinger_upper"].notna().any() and bars["bollinger_lower"].notna().any():
            fig.add_trace(
                go.Scatter(
                    x=bars["date"],
                    y=bars["bollinger_upper"],
                    name="Bollinger upper",
                    mode="lines",
                    line={"width": 1, "dash": "dot"},
                ),
                row=1,
                col=1,
            )
            fig.add_trace(
                go.Scatter(
                    x=bars["date"],
                    y=bars["bollinger_lower"],
                    name="Bollinger lower",
                    mode="lines",
                    line={"width": 1, "dash": "dot"},
                    fill="tonexty",
                    opacity=0.18,
                ),
                row=1,
                col=1,
            )

    for label in overlays:
        spec = OVERLAY_COLUMNS.get(label)
        if spec is None:
            continue
        column, _ = spec
        if column not in bars or not bars[column].notna().any():
            continue
        fig.add_trace(
            go.Scatter(
                x=bars["date"],
                y=bars[column],
                mode="lines",
                name=label,
                line={"width": 1.2},
            ),
            row=1,
            col=1,
        )

    if show_smc:
        _add_smc_markers(fig, bars)

    volume_colors = [
        "#10B981" if close >= open_price else "#EF4444"
        for open_price, close in zip(bars["open"], bars["close"], strict=True)
    ]
    fig.add_trace(
        go.Bar(
            x=bars["date"],
            y=bars["volume"],
            name="Volume",
            marker_color=volume_colors,
            opacity=0.72,
        ),
        row=2,
        col=1,
    )

    current_row = 3
    for panel in available_panels:
        _, columns = panel_specs[panel]
        for column in columns:
            if column not in bars or not bars[column].notna().any():
                continue
            if column in {"macd_histogram", "volume_ratio", "volume_ratio_20d"}:
                fig.add_trace(
                    go.Bar(x=bars["date"], y=bars[column], name=column.replace("_", " ").title(), opacity=0.55),
                    row=current_row,
                    col=1,
                )
            else:
                fig.add_trace(
                    go.Scatter(
                        x=bars["date"],
                        y=bars[column],
                        mode="lines",
                        name=column.replace("_", " ").upper(),
                    ),
                    row=current_row,
                    col=1,
                )
        if panel == "RSI (14)":
            fig.add_hline(y=70, line_dash="dash", opacity=0.5, row=current_row, col=1)
            fig.add_hline(y=30, line_dash="dash", opacity=0.5, row=current_row, col=1)
            fig.update_yaxes(range=[0, 100], row=current_row, col=1)
        elif panel == "Stochastic":
            fig.add_hline(y=80, line_dash="dash", opacity=0.5, row=current_row, col=1)
            fig.add_hline(y=20, line_dash="dash", opacity=0.5, row=current_row, col=1)
            fig.update_yaxes(range=[0, 100], row=current_row, col=1)
        current_row += 1

    # The dashboard registers its NEPSE theme in common.py. Keep the chart
    # helper independently testable and resilient to alternate entry points.
    chart_template = "plotly_dark+nepse" if "nepse" in pio.templates else "plotly_dark"
    fig.update_layout(
        height=620 + 190 * len(available_panels),
        template=chart_template,
        hovermode="x unified",
        dragmode="pan",
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
        margin={"l": 18, "r": 18, "t": 78, "b": 18},
        xaxis_rangeslider_visible=False,
        uirevision=f"{symbol}-{chart_style}",
    )
    fig.update_yaxes(title_text="NPR", row=1, col=1)
    fig.update_yaxes(title_text="Shares", row=2, col=1)
    return fig


def _request_analysis(symbol: str, history: int, as_of: date) -> dict[str, Any]:
    """Read chart history and latest available date from existing API endpoints."""
    try:
        from common import API_BASE, auth_headers
    except ModuleNotFoundError:
        from dashboard.common import API_BASE, auth_headers

    normalized = symbol.strip().upper()
    latest_date: date | None = None
    latest_params: dict[str, str | int] = {"symbol": normalized, "limit": 1}
    latest_response = requests.get(
        f"{API_BASE}/market/prices",
        params=latest_params,
        timeout=20,
    )
    if latest_response.ok:
        latest_rows = latest_response.json()
        if isinstance(latest_rows, list) and latest_rows:
            latest_value = latest_rows[0].get("date")
            if latest_value:
                latest_date = date.fromisoformat(str(latest_value)[:10])

    effective_as_of = min(as_of, latest_date) if latest_date else as_of
    params: dict[str, str | int] = {"limit": int(history)}
    if latest_date is not None or as_of < date.today():
        params["as_of"] = effective_as_of.isoformat()

    response = requests.get(
        f"{API_BASE}/analysis/technical/{normalized}",
        params=params,
        headers=auth_headers(),
        timeout=60,
    )
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail", response.text)
        except (ValueError, AttributeError):
            detail = response.text
        raise ValueError(f"Analysis API returned {response.status_code}: {detail}")
    result = response.json()
    if not isinstance(result, dict):
        raise ValueError("The analysis API returned an unexpected response.")
    if latest_date and as_of > latest_date:
        result["_chart_notice"] = (
            f"No bar exists for {as_of.isoformat()}; showing the latest available session "
            f"({latest_date.isoformat()})."
        )
    return result


def page_interactive_chart_studio() -> None:
    """Render an interactive chart workbench driven by the existing read-only API."""
    import streamlit as st

    try:
        from common import render_hero
    except ModuleNotFoundError:
        from dashboard.common import render_hero

    render_hero(
        "Interactive Chart Studio",
        "Explore NEPSE daily price action, technical indicators and SMC event proxies with responsive, zoomable charts.",
    )
    st.caption(
        "Charts use stored daily OHLCV observations and the existing technical-analysis API. "
        "They are research visuals, not live executable quotes or broker instructions."
    )

    control_cols = st.columns([1.0, 1.0, 1.0, 1.2])
    with control_cols[0]:
        symbol = st.text_input(
            "NEPSE symbol",
            value=st.session_state.get("chart_studio_symbol", "NABIL"),
            max_chars=20,
            key="chart_studio_symbol_input",
        ).strip().upper()
    with control_cols[1]:
        history = st.select_slider(
            "History (sessions)",
            options=[60, 90, 120, 180, 250, 365, 500],
            value=250,
            key="chart_studio_history",
        )
    with control_cols[2]:
        chart_style = st.selectbox(
            "Price display",
            ["Candlestick", "Line", "Area"],
            key="chart_studio_style",
        )
    with control_cols[3]:
        as_of = st.date_input(
            "Analyse through",
            value=date.today(),
            key="chart_studio_as_of",
        )

    overlay_col, panel_col = st.columns([1.2, 1.2])
    with overlay_col:
        overlays = st.multiselect(
            "Price overlays",
            options=[
                "EMA 9",
                "EMA 20",
                "EMA 21",
                "EMA 50",
                "SMA 20",
                "SMA 50",
                "SMA 200",
                "Bollinger Bands",
            ],
            default=["EMA 20", "EMA 50", "SMA 50"],
            key="chart_studio_overlays",
        )
    with panel_col:
        panels = st.multiselect(
            "Indicator panels",
            options=["MACD", "RSI (14)", "ADX / DI", "Stochastic", "ATR (%)", "Volume ratio"],
            default=["MACD", "RSI (14)"],
            key="chart_studio_panels",
        )

    smc_col, action_col = st.columns([1, 3])
    with smc_col:
        show_smc = st.toggle("Show SMC markers", value=True, key="chart_studio_smc")
    with action_col:
        load_clicked = st.button(
            "Load / Refresh interactive chart",
            type="primary",
            use_container_width=True,
            key="chart_studio_load",
        )

    payload_key = f"chart_studio_payload_{symbol}"
    if load_clicked:
        if not symbol or not symbol.replace(".", "").replace("-", "").isalnum():
            st.warning("Enter a valid NEPSE symbol.")
            return
        with st.spinner(f"Loading {symbol} historical analysis…"):
            try:
                payload = _request_analysis(symbol, int(history), as_of)
                st.session_state[payload_key] = payload
                st.session_state["chart_studio_symbol"] = symbol
            except (requests.RequestException, ValueError) as exc:
                st.error(f"Could not load chart data: {exc}")
                return

    payload = st.session_state.get(payload_key)
    if not isinstance(payload, dict):
        st.info("Enter a NEPSE symbol and load its chart to begin exploring.")
        return

    if payload.get("_chart_notice"):
        st.info(str(payload["_chart_notice"]))

    bars = _prepare_chart_frame(payload)
    if bars.empty:
        st.warning("The API did not return enough valid OHLCV observations to draw this chart.")
        return

    research = payload.get("composite_research_model")
    research = research if isinstance(research, dict) else {}
    score_col, buy_col, sell_col, close_col, date_col = st.columns(5)
    score_col.metric("Research signal", str(research.get("signal") or "Unavailable"))
    buy_col.metric("BUY evidence", f"{research.get('buy_score', '—')}/100" if research.get("buy_score") is not None else "—")
    sell_col.metric("SELL evidence", f"{research.get('sell_score', '—')}/100" if research.get("sell_score") is not None else "—")
    close_col.metric("Last close", f"NPR {float(bars.iloc[-1]['close']):,.2f}")
    date_col.metric("Last session", bars.iloc[-1]["date"].date().isoformat())

    discontinuity = payload.get("price_discontinuity")
    if isinstance(discontinuity, dict) and discontinuity.get("flagged"):
        st.warning(
            f"Price discontinuity flagged on {discontinuity.get('event_date')}. "
            "Earlier raw observations are excluded from the indicator history."
        )

    st.plotly_chart(
        _build_chart_figure(bars, symbol, chart_style, overlays, panels, show_smc),
        use_container_width=True,
        key=f"chart_studio_figure_{symbol}",
        config={
            "scrollZoom": True,
            "displaylogo": False,
            "responsive": True,
            "modeBarButtonsToAdd": ["drawline", "drawopenpath", "eraseshape"],
        },
    )

    recent_events = payload.get("recent_smc_events")
    events_frame = pd.DataFrame(recent_events if isinstance(recent_events, list) else [])
    if not events_frame.empty:
        with st.expander("Recent confirmed SMC events", expanded=False):
            st.dataframe(events_frame, use_container_width=True, hide_index=True)

    with st.expander("Chart notes and interpretation", expanded=False):
        st.write(
            "BOS/CHoCH, FVG, liquidity-sweep and order-block markers are deterministic "
            "daily-OHLC approximations. They are not verified institutional order flow. "
            "The canonical composite BUY/SELL model remains separate from these chart overlays."
        )
        st.caption(
            "Stored prices are raw and are not corporate-action adjusted. Check flagged "
            "discontinuities, freshness and liquidity before interpreting returns. "
            "Evidence scores are not probabilities of profit."
        )
