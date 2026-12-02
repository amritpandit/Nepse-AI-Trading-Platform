"""Read-only preflight checks that prevent empty or unsafe saved backtests."""

from __future__ import annotations

from datetime import date
from typing import Any

import sqlalchemy as sa
from app.models.benchmark import NEPSEIndex
from app.models.data_quality import DataTrust
from app.models.feature import Feature
from app.models.price import Price
from app.models.stock import Stock
from app.models.strategy import Strategy
from sqlalchemy.orm import Session

MIN_FEATURE_COVERAGE_PCT = 70.0
DATA_TRUST_SAFE_THRESHOLD = 0.7


class BacktestReadinessService:
    """Inspect persisted market, feature and trust coverage without writing data."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def inspect(
        self,
        strategy_id: int,
        start_date: str,
        end_date: str,
    ) -> dict[str, Any]:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date)
        blockers: list[str] = []
        warnings: list[str] = []

        if end < start:
            return {
                "ready": False,
                "status": "not_ready",
                "strategy_id": strategy_id,
                "start_date": start_date,
                "end_date": end_date,
                "blockers": ["end_date must be on or after start_date"],
                "warnings": [],
                "checks": {},
                "symbols": [],
            }

        strategy = self.session.get(Strategy, strategy_id)
        if strategy is None:
            return {
                "ready": False,
                "status": "not_ready",
                "strategy_id": strategy_id,
                "start_date": start_date,
                "end_date": end_date,
                "blockers": [f"Strategy {strategy_id} not found"],
                "warnings": [],
                "checks": {},
                "symbols": [],
            }

        raw_symbols = strategy.config.get("symbols", [])
        symbols = list(dict.fromkeys(
            item.strip().upper()
            for item in raw_symbols
            if isinstance(item, str) and item.strip()
        )) if isinstance(raw_symbols, list) else []
        if not symbols:
            blockers.append("Strategy has no valid symbols configured")

        benchmark_sessions = int(
            self.session.scalar(
                sa.select(sa.func.count())
                .select_from(NEPSEIndex)
                .where(NEPSEIndex.date >= start, NEPSEIndex.date <= end)
            )
            or 0
        )
        if benchmark_sessions == 0:
            blockers.append("No observed NEPSE benchmark sessions in the requested date range")

        total_stocks = int(self.session.scalar(sa.select(sa.func.count()).select_from(Stock)) or 0)
        latest_trust_score = (
            sa.select(DataTrust.trust_score)
            .where(DataTrust.stock_id == Stock.id)
            .order_by(DataTrust.date.desc(), DataTrust.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        trust_rows = self.session.execute(
            sa.select(Stock.id, latest_trust_score.label("latest_trust_score"))
        ).all()
        unsafe_stocks = sum(
            1
            for _stock_id, score in trust_rows
            if score is None or float(score) < DATA_TRUST_SAFE_THRESHOLD
        )
        unsafe_ratio = unsafe_stocks / total_stocks if total_stocks else 1.0
        if unsafe_ratio >= 0.5:
            system_mode = "SAFE_MODE"
        elif unsafe_ratio >= 0.2:
            system_mode = "DEGRADED"
        else:
            system_mode = "NORMAL"

        if system_mode == "SAFE_MODE":
            blockers.append(
                "Global data-quality mode is SAFE_MODE: latest trust is missing or below "
                f"{DATA_TRUST_SAFE_THRESHOLD:.0%} for {unsafe_stocks}/{total_stocks} stocks"
            )
        elif system_mode == "DEGRADED":
            warnings.append(
                "Global data-quality mode is DEGRADED; backtest execution will use the "
                "existing quality gate and exclude unsafe symbol/date observations"
            )

        price_rows = self.session.execute(
            sa.select(Stock.symbol, sa.func.count(Price.id), sa.func.count(sa.distinct(Price.date)))
            .join(Price, Price.stock_id == Stock.id)
            .where(
                Stock.symbol.in_(symbols) if symbols else sa.false(),
                Price.date >= start,
                Price.date <= end,
            )
            .group_by(Stock.symbol)
        ).all()
        price_coverage = {
            str(symbol): {"price_rows": int(rows), "price_dates": int(dates)}
            for symbol, rows, dates in price_rows
        }

        feature_rows = self.session.execute(
            sa.select(Stock.symbol, sa.func.count(Feature.id), sa.func.count(sa.distinct(Feature.date)))
            .join(Feature, Feature.stock_id == Stock.id)
            .where(
                Stock.symbol.in_(symbols) if symbols else sa.false(),
                Feature.date >= start,
                Feature.date <= end,
            )
            .group_by(Stock.symbol)
        ).all()
        feature_coverage = {
            str(symbol): {"feature_rows": int(rows), "feature_dates": int(dates)}
            for symbol, rows, dates in feature_rows
        }

        symbol_results: list[dict[str, Any]] = []
        for symbol in symbols:
            prices = price_coverage.get(symbol, {"price_rows": 0, "price_dates": 0})
            features = feature_coverage.get(symbol, {"feature_rows": 0, "feature_dates": 0})
            price_dates = prices["price_dates"]
            feature_dates = features["feature_dates"]
            coverage_pct = feature_dates / price_dates * 100.0 if price_dates else 0.0
            reasons: list[str] = []
            if price_dates == 0:
                reasons.append("no price observations")
            elif feature_dates == 0:
                reasons.append("no persisted features")
            elif coverage_pct < MIN_FEATURE_COVERAGE_PCT:
                reasons.append(
                    f"feature coverage {coverage_pct:.1f}% is below "
                    f"{MIN_FEATURE_COVERAGE_PCT:.0f}%"
                )
            if reasons:
                blockers.append(f"{symbol}: " + "; ".join(reasons))
            symbol_results.append(
                {
                    "symbol": symbol,
                    "price_rows": prices["price_rows"],
                    "price_dates": price_dates,
                    "feature_rows": features["feature_rows"],
                    "feature_dates": feature_dates,
                    "feature_coverage_pct": round(coverage_pct, 2),
                    "ready": not reasons,
                    "blockers": reasons,
                }
            )

        ready = not blockers
        return {
            "ready": ready,
            "status": "ready" if ready else "not_ready",
            "strategy_id": strategy_id,
            "strategy_name": strategy.name,
            "strategy_version": strategy.version,
            "start_date": start_date,
            "end_date": end_date,
            "blockers": blockers,
            "warnings": warnings,
            "checks": {
                "benchmark_sessions": benchmark_sessions,
                "system_mode": system_mode,
                "total_stocks": total_stocks,
                "unsafe_stocks": unsafe_stocks,
                "unsafe_ratio_pct": round(unsafe_ratio * 100.0, 2),
                "min_feature_coverage_pct": MIN_FEATURE_COVERAGE_PCT,
                "symbols_requested": len(symbols),
                "symbols_ready": sum(1 for item in symbol_results if item["ready"]),
            },
            "symbols": symbol_results,
            "write_side_effects": False,
        }
