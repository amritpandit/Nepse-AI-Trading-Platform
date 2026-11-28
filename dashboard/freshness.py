"""Pure market-data freshness helpers shared by the Streamlit screener and tests."""

from typing import Any

import pandas as pd


def summarize_snapshot_freshness(
    frame: pd.DataFrame,
    reference_session: str | None = None,
    freshness_days: int = 7,
) -> tuple[str | None, int, int, pd.DataFrame, pd.DataFrame]:
    """Return exact-session coverage, within-window coverage, stale rows and recent gaps.

    A symbol can miss the latest session without being stale. The distinction is
    important for thinly traded but still-listed securities such as BNL.
    """
    if freshness_days < 0:
        raise ValueError("freshness_days must be non-negative")

    date_values = (
        frame["As of"]
        if "As of" in frame
        else pd.Series(index=frame.index, dtype="object")
    )
    parsed_dates = pd.to_datetime(date_values, errors="coerce")
    observed_latest = parsed_dates.max()
    requested_reference = pd.to_datetime(reference_session, errors="coerce")
    reference_value = (
        requested_reference
        if not pd.isna(requested_reference)
        else observed_latest
    )

    if pd.isna(reference_value):
        latest_session = None
        exact_session = pd.Series(False, index=frame.index, dtype=bool)
        within_window = pd.Series(False, index=frame.index, dtype=bool)
    else:
        latest_session = pd.Timestamp(reference_value).date().isoformat()
        exact_session = parsed_dates.eq(reference_value)
        lower_bound = reference_value - pd.Timedelta(days=freshness_days)
        within_window = parsed_dates.notna() & parsed_dates.ge(lower_bound) & parsed_dates.le(reference_value)

    exception_columns = [
        column
        for column in ("Symbol", "Company", "Signal", "Data status", "As of")
        if column in frame.columns
    ]
    stale_exceptions = frame.loc[~within_window, exception_columns].copy()
    recent_gaps = frame.loc[within_window & ~exact_session, exception_columns].copy()

    if "As of" in stale_exceptions.columns:
        stale_exceptions = stale_exceptions.sort_values(
            "As of", ascending=True, na_position="first"
        )
    if "As of" in recent_gaps.columns:
        recent_gaps = recent_gaps.sort_values(
            "As of", ascending=True, na_position="first"
        )

    return (
        latest_session,
        int(exact_session.sum()),
        int(within_window.sum()),
        stale_exceptions,
        recent_gaps,
    )
