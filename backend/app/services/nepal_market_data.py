"""Importer for the public, versioned NEPSE daily OHLCV research dataset.

Prices are stored exactly as published (not corporate-action adjusted). The
research endpoints must disclose that limitation and flag suspicious price
discontinuities rather than silently adjusting historical prices.
"""
from __future__ import annotations

import csv
import io
import json
import logging
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
import sqlalchemy as sa
from app.db.session import session_scope
from app.models.benchmark import NEPSEIndex
from app.models.data_source import DataSource, IngestionLog
from app.models.price import Price
from app.models.stock import Stock
from app.services.stock_lifecycle import (
    is_symbol_tradable,
    non_tradable_lifecycle_overrides,
)
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

DATASET_BASE_URL = "https://raw.githubusercontent.com/binayabaral/nepal-market-data/main"
REFERENCE_PATH = "data/reference/nepse-symbols.csv"
INDEX_PATH = "data/nepse/NEPSE_INDEX.csv"
DATASET_ATTRIBUTION = (
    "nepal-market-data by Binaya Baral; public MIT-licensed dataset; "
    "daily prices are raw and are not adjusted for corporate actions."
)
MISSING = {"", "-", "--", "n/a", "na", "nan", "none"}


def _decimal(value: Any) -> Decimal | None:
    text = str(value or "").strip().replace(",", "")
    if text.lower() in MISSING:
        return None
    try:
        result = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _int_value(value: Any) -> int | None:
    number = _decimal(value)
    if number is None:
        return None
    try:
        return int(number)
    except (ValueError, OverflowError):
        return None


def _parse_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None


def _read_csv(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


class NepalMarketDataImporter:
    """Download the public symbol catalogue and ingest bounded batches of OHLCV."""

    def __init__(
        self,
        session: Session | None = None,
        client: httpx.Client | None = None,
        base_url: str = DATASET_BASE_URL,
        timeout_seconds: float = 20.0,
    ) -> None:
        self._session = session
        self._client = client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": "Nepse-AI-Research/1.0"},
        )
        self._owns_client = client is None
        self.base_url = base_url.rstrip("/")

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _get_csv(self, path: str) -> list[dict[str, str]]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        response = self._client.get(url)
        response.raise_for_status()
        return _read_csv(response.text)

    def _get_or_create_data_source(self, session: Session, name: str) -> DataSource:
        """Link future import logs to a stable source registry record."""
        source = session.scalar(sa.select(DataSource).where(DataSource.name == name))
        if source is None:
            source = DataSource(name=name, type="csv", priority=1, is_active=True)
            session.add(source)
            session.flush()
        return source


    def list_listed_ordinary_equities(self) -> list[dict[str, str]]:
        """Return source-catalogued listed ordinary shares before lifecycle review."""
        rows = self._get_csv(REFERENCE_PATH)
        eligible = [
            row
            for row in rows
            if row.get("status", "").strip().lower() == "listed"
            and row.get("instrument_type", "").strip().lower() == "ordinary"
            and row.get("symbol", "").strip()
        ]
        return sorted(eligible, key=lambda row: row["symbol"].strip().upper())

    def list_tradable_equities(self) -> list[dict[str, str]]:
        """Exclude reviewed suspensions, acquisitions and delistings from new scans."""
        return [
            row
            for row in self.list_listed_ordinary_equities()
            if is_symbol_tradable(row["symbol"])
        ]

    def sync_equities(
        self,
        offset: int = 0,
        batch_size: int = 5,
        symbols: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        dry_run: bool = False,
        automation_run_id: int | None = None,
    ) -> dict[str, Any]:
        """Import one bounded catalogue batch; repeat with next_offset until done."""
        if offset < 0 or not 1 <= batch_size <= 15:
            raise ValueError("offset must be >= 0 and batch_size must be between 1 and 15")
        if symbols and len([symbol for symbol in symbols if symbol.strip()]) > batch_size:
            raise ValueError("explicit symbols cannot exceed batch_size")
        start = _parse_date(start_date) if start_date else None
        end = _parse_date(end_date) if end_date else None
        if start_date and start is None:
            raise ValueError("start_date must use YYYY-MM-DD")
        if end_date and end is None:
            raise ValueError("end_date must use YYYY-MM-DD")
        if start and end and start > end:
            raise ValueError("start_date must not be after end_date")

        started = datetime.now(UTC)
        source_catalogue = self.list_listed_ordinary_equities()
        source_catalogue_symbols = [
            row["symbol"].strip().upper()
            for row in source_catalogue
            if row.get("symbol", "").strip()
        ]
        source_symbol_set = set(source_catalogue_symbols)
        # Apply known exclusions even if a future upstream catalogue drops the
        # symbol entirely; the database row and its historical prices remain.
        lifecycle_exclusions = non_tradable_lifecycle_overrides()
        excluded_symbol_set = {item["symbol"] for item in lifecycle_exclusions}
        catalogue = [
            row
            for row in source_catalogue
            if row["symbol"].strip().upper() not in excluded_symbol_set
        ]
        catalogue_count = len(catalogue)
        catalogue_symbols = [
            row["symbol"].strip().upper()
            for row in catalogue
            if row.get("symbol", "").strip()
        ]
        if symbols:
            requested = {symbol.strip().upper() for symbol in symbols if symbol.strip()}
            missing = sorted(requested - source_symbol_set)
            symbols_excluded_by_lifecycle = sorted(requested & excluded_symbol_set)
            catalogue = [
                row for row in catalogue
                if row["symbol"].strip().upper() in requested
            ]
        else:
            missing = []
            symbols_excluded_by_lifecycle = sorted(excluded_symbol_set)
            catalogue = catalogue[offset : offset + batch_size]

        fetched_rows = inserted = updated = rejected = duplicate_rows = 0
        successful: list[str] = []
        full_history_backfill_symbols: list[str] = []
        source_latest_dates: dict[str, str | None] = {}
        errors: list[dict[str, str]] = []
        rejected_by_symbol_date: dict[str, dict[str, int]] = {}
        invalid_date_rows_by_symbol: dict[str, int] = {}

        with session_scope(self._session) as session:
            source_id = (
                self._get_or_create_data_source(session, "nepal-market-data").id
                if not dry_run
                else None
            )
            if not dry_run:
                # Keep delisted, suspended and acquired rows for history, but
                # prevent the upstream generic "listed" flag from reactivating them.
                for lifecycle in lifecycle_exclusions:
                    inactive_stock = session.scalar(
                        sa.select(Stock).where(Stock.symbol == lifecycle["symbol"])
                    )
                    if inactive_stock is not None:
                        inactive_stock.is_active = False
            for meta in catalogue:
                symbol = meta["symbol"].strip().upper()
                file_symbol = symbol.replace("/", "-")
                try:
                    rows = self._get_csv(f"data/nepse/{file_symbol}.csv")
                except httpx.HTTPError as exc:
                    errors.append({"symbol": symbol, "error": f"download_failed: {exc}"})
                    continue

                source_dates = [
                    parsed_date
                    for row in rows
                    if (parsed_date := _parse_date(row.get("published_date"))) is not None
                ]
                source_latest_dates[symbol] = (
                    max(source_dates).isoformat() if source_dates else None
                )

                stock = session.scalar(sa.select(Stock).where(Stock.symbol == symbol))
                needs_full_history_backfill = stock is None
                if stock is not None:
                    first_price_id = session.scalar(
                        sa.select(Price.id)
                        .where(Price.stock_id == stock.id)
                        .limit(1)
                    )
                    needs_full_history_backfill = first_price_id is None
                if needs_full_history_backfill:
                    full_history_backfill_symbols.append(symbol)

                if not dry_run:
                    if stock is None:
                        stock = Stock(symbol=symbol)
                        session.add(stock)
                        session.flush()
                    stock.name = meta.get("name") or stock.name
                    stock.sector = meta.get("sector") or stock.sector
                    stock.instrument_type = "ordinary"
                    stock.is_active = is_symbol_tradable(symbol)

                parsed: dict[date, dict[str, Any]] = {}
                symbol_rejects: dict[str, int] = {}
                invalid_date_rows = 0
                for row in rows:
                    row_date = _parse_date(row.get("published_date"))
                    if row_date is None:
                        rejected += 1
                        invalid_date_rows += 1
                        continue
                    if (
                        (start and row_date < start and not needs_full_history_backfill)
                        or (end and row_date > end)
                    ):
                        continue
                    fetched_rows += 1
                    o = _decimal(row.get("open"))
                    h = _decimal(row.get("high"))
                    low = _decimal(row.get("low"))
                    close = _decimal(row.get("close"))
                    volume = _int_value(row.get("traded_quantity")) or 0
                    ohlc_values = [value for value in (o, h, low, close) if value is not None]
                    valid = (
                        len(ohlc_values) == 4
                        and all(value > 0 for value in ohlc_values)
                        and h is not None
                        and low is not None
                        and h >= max(ohlc_values)
                        and low <= min(ohlc_values)
                        and volume >= 0
                    )
                    if not valid:
                        rejected += 1
                        date_key = row_date.isoformat()
                        symbol_rejects[date_key] = symbol_rejects.get(date_key, 0) + 1
                        continue
                    if row_date in parsed:
                        duplicate_rows += 1
                    parsed[row_date] = {
                        "open": o,
                        "high": h,
                        "low": low,
                        "close": close,
                        "volume": volume,
                    }

                if dry_run:
                    successful.append(symbol)
                    continue

                # Keep a compact, date-addressable audit trail in the ingestion log.
                # The data-quality service uses the latest complete import record
                # for a symbol/date; repeated imports are not cumulatively counted.
                rejected_by_symbol_date[symbol] = symbol_rejects
                if invalid_date_rows:
                    invalid_date_rows_by_symbol[symbol] = invalid_date_rows

                if stock is None:
                    raise RuntimeError(f"Stock metadata was not initialized for {symbol}")
                if parsed:
                    existing_rows = session.scalars(
                        sa.select(Price).where(
                            Price.stock_id == stock.id,
                            Price.date.in_(list(parsed)),
                        )
                    ).all()
                    existing = {item.date: item for item in existing_rows}
                    for row_date, values in parsed.items():
                        current = existing.get(row_date)
                        if current is None:
                            session.add(
                                Price(
                                    stock_id=stock.id,
                                    date=row_date,
                                    **values,
                                )
                            )
                            inserted += 1
                        else:
                            for field, value in values.items():
                                setattr(current, field, value)
                            updated += 1
                successful.append(symbol)

            if not dry_run:
                audit_payload = {
                    "audit_version": 3,
                    "automation_run_id": automation_run_id,
                    "catalogue_count": catalogue_count,
                    "catalogue_symbols": catalogue_symbols,
                    "source_catalogue_count": len(source_catalogue_symbols),
                    "source_catalogue_symbols": source_catalogue_symbols,
                    "lifecycle_exclusions": lifecycle_exclusions,
                    "start_date": start.isoformat() if start else None,
                    "end_date": end.isoformat() if end else None,
                    "processed_symbols": successful,
                    "full_history_backfill_symbols": full_history_backfill_symbols,
                    "source_latest_dates": source_latest_dates,
                    "rejected_by_symbol_date": rejected_by_symbol_date,
                    "invalid_date_rows_by_symbol": invalid_date_rows_by_symbol,
                    "download_errors": errors,
                }
                session.add(
                    IngestionLog(
                        source="nepal-market-data",
                        source_id=source_id,
                        status="failed" if errors else "success",
                        records_fetched=fetched_rows,
                        records_inserted=inserted,
                        records_rejected=rejected,
                        duration_seconds=(datetime.now(UTC) - started).total_seconds(),
                        errors=json.dumps(audit_payload, sort_keys=True),
                        started_at=started,
                        completed_at=datetime.now(UTC),
                    )
                )
                session.commit()

        next_offset = None
        if not symbols and offset + len(catalogue) < catalogue_count:
            next_offset = offset + len(catalogue)

        return {
            "source": "nepal-market-data",
            "attribution": DATASET_ATTRIBUTION,
            "corporate_action_adjusted": False,
            "catalogue_tradable_equities": catalogue_count,
            "catalogue_symbols_count": len(catalogue_symbols),
            "catalogue_symbols": catalogue_symbols,
            "source_catalogue_listed_ordinary_count": len(source_catalogue_symbols),
            "lifecycle_exclusions": lifecycle_exclusions,
            "symbols_excluded_by_lifecycle": symbols_excluded_by_lifecycle,
            "full_history_backfill_symbols": full_history_backfill_symbols,
            "source_latest_dates": source_latest_dates,
            "batch_offset": offset,
            "batch_size": batch_size,
            "symbols_requested": len(catalogue),
            "symbols_succeeded": len(successful),
            "symbols": successful,
            "symbols_missing_from_catalogue": missing,
            "rows_fetched": fetched_rows,
            "rows_inserted": 0 if dry_run else inserted,
            "rows_updated": 0 if dry_run else updated,
            "rows_rejected": rejected,
            "duplicate_dates_in_source": duplicate_rows,
            "errors": errors,
            "dry_run": dry_run,
            "next_offset": next_offset,
        }

    def sync_nepse_index(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Import NEPSE Index history as a benchmark series, never as a tradable stock."""
        start = _parse_date(start_date) if start_date else None
        end = _parse_date(end_date) if end_date else None
        if start_date and start is None:
            raise ValueError("start_date must use YYYY-MM-DD")
        if end_date and end is None:
            raise ValueError("end_date must use YYYY-MM-DD")
        rows = self._get_csv(INDEX_PATH)
        parsed: dict[date, dict[str, Any]] = {}
        rejected = duplicates = 0
        latest_source_date: date | None = None
        for row in rows:
            row_date = _parse_date(row.get("published_date"))
            close = _decimal(row.get("close"))
            if row_date is None or close is None or close <= 0:
                rejected += 1
                continue
            if latest_source_date is None or row_date > latest_source_date:
                latest_source_date = row_date
            if (start and row_date < start) or (end and row_date > end):
                continue
            values: dict[str, float | int] = {
                "open": float(_decimal(row.get("open")) or close),
                "high": float(_decimal(row.get("high")) or close),
                "low": float(_decimal(row.get("low")) or close),
                "close": float(close),
                "volume": int(_int_value(row.get("traded_quantity")) or 0),
            }
            if values["high"] < max(values["open"], values["close"]):
                rejected += 1
                continue
            if values["low"] > min(values["open"], values["close"]):
                rejected += 1
                continue
            if row_date in parsed:
                duplicates += 1
            parsed[row_date] = values

        inserted = updated = 0
        if not dry_run:
            with session_scope(self._session) as session:
                source = self._get_or_create_data_source(session, "nepal-market-data-index")
                existing_rows = session.scalars(
                    sa.select(NEPSEIndex).where(NEPSEIndex.date.in_(list(parsed)))
                ).all() if parsed else []
                existing = {item.date: item for item in existing_rows}
                for row_date, values in parsed.items():
                    current = existing.get(row_date)
                    if current is None:
                        session.add(NEPSEIndex(date=row_date, **values))
                        inserted += 1
                    else:
                        for field, value in values.items():
                            setattr(current, field, value)
                        updated += 1
                session.add(
                    IngestionLog(
                        source="nepal-market-data-index",
                        source_id=source.id,
                        status="success",
                        records_fetched=len(rows),
                        records_inserted=inserted,
                        records_rejected=rejected,
                        duration_seconds=0.0,
                        errors=None,
                        started_at=datetime.now(UTC),
                        completed_at=datetime.now(UTC),
                    )
                )
                session.commit()

        return {
            "source": "nepal-market-data",
            "series": "NEPSE_INDEX",
            "role": "benchmark_only",
            "attribution": DATASET_ATTRIBUTION,
            "records_fetched": len(rows),
            "valid_sessions": len(parsed),
            "inserted": 0 if dry_run else inserted,
            "updated": 0 if dry_run else updated,
            "rejected": rejected,
            "duplicate_dates_in_source": duplicates,
            "source_latest_date": latest_source_date.isoformat() if latest_source_date else None,
            "dry_run": dry_run,
        }
