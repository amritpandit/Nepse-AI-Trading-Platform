"""Market-context, sector ranking and tradable-stock research routes."""
from __future__ import annotations

import hmac
import json
import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import jwt
import numpy as np
import sqlalchemy as sa
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientError, PyJWTError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from app.core.config import settings
from app.core.security import get_current_user
from app.db.session import get_db
from app.models.automation_run import AutomationRun
from app.models.benchmark import NEPSEIndex
from app.models.data_source import IngestionLog
from app.models.price import Price
from app.models.research_validation_run import ResearchValidationRun
from app.models.signal import Signal
from app.models.stock import Stock
from app.models.user import User
from app.services.data_quality import DataQualityService
from app.services.feature import FeatureService
from app.services.nepal_market_data import NepalMarketDataImporter
from app.services.nepal_transaction_costs import NepalEquityTransactionCostModel
from app.services.stock_lifecycle import get_symbol_lifecycle
from app.services.stock_sector_research import DISCONTINUITY_THRESHOLD, StockSectorResearchService
from app.services.universe_score_validation import UniverseScoreValidationService
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy.orm import Session

router = APIRouter(prefix="/research", tags=["research"])
logger = logging.getLogger(__name__)

GITHUB_ACTIONS_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
GITHUB_ACTIONS_OIDC_AUDIENCE = "nepse-ai-automation"
GITHUB_ACTIONS_REPOSITORY = "amritpandit/Nepse-AI-Trading-Platform"
GITHUB_ACTIONS_REPOSITORY_ID = "1469481611"
GITHUB_ACTIONS_OWNER_ID = "357862676"
GITHUB_ACTIONS_WORKFLOW_REF = (
    "amritpandit/Nepse-AI-Trading-Platform/"
    ".github/workflows/nepse-automated-scan.yml@refs/heads/main"
)
_github_actions_jwks = PyJWKClient(
    f"{GITHUB_ACTIONS_OIDC_ISSUER}/.well-known/jwks",
    cache_keys=True,
)
DbSession = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


FORWARD_HORIZONS = (1, 5, 10, 20)
FORWARD_REFERENCE_NOTIONAL_NPR = Decimal("100000.00")
FORWARD_SLIPPAGE_BPS = Decimal("5.0")
FORWARD_OUTCOME_MODEL_VERSION = "nepal_fee_aware_v1"


def _decimal_value(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return None
    return result if result.is_finite() and result > 0 else None


def _money_value(value: Decimal) -> float:
    return round(float(value), 2)


def _buy_net_outcome(
    entry_open: Any,
    exit_close: Any,
    entry_date: date,
    exit_date: date,
) -> dict[str, Any]:
    """Fee- and slippage-aware illustrative BUY return for a fixed NPR ticket."""
    entry = _decimal_value(entry_open)
    exit_price = _decimal_value(exit_close)
    if entry is None or exit_price is None:
        return {"net_status": "unavailable", "net_reason": "Missing valid entry or exit price"}

    slippage = FORWARD_SLIPPAGE_BPS / Decimal("10000")
    entry_fill = entry * (Decimal("1") + slippage)
    exit_fill = exit_price * (Decimal("1") - slippage)
    quantity = int(FORWARD_REFERENCE_NOTIONAL_NPR // entry_fill)
    if quantity < 1:
        return {
            "net_status": "unavailable",
            "net_reason": "NPR 100,000 reference ticket cannot acquire one whole share",
        }

    model = NepalEquityTransactionCostModel()
    try:
        # Include entry costs within the reference cash budget, not on top of it.
        entry_cost = None
        entry_notional = Decimal("0")
        while quantity > 0:
            entry_notional = entry_fill * quantity
            entry_cost = model.calculate(entry_notional, entry_date, "BUY")
            if entry_notional + entry_cost.total <= FORWARD_REFERENCE_NOTIONAL_NPR:
                break
            quantity -= 1
        if quantity < 1 or entry_cost is None:
            return {
                "net_status": "unavailable",
                "net_reason": "NPR 100,000 reference ticket cannot cover one share plus modeled entry costs",
            }
        exit_notional = exit_fill * quantity
        exit_cost = model.calculate(exit_notional, exit_date, "SELL")
    except ValueError as exc:
        return {"net_status": "unavailable", "net_reason": str(exc)}

    invested = entry_notional + entry_cost.total
    proceeds = exit_notional - exit_cost.total
    net_profit = proceeds - invested
    net_return = (proceeds / invested - Decimal("1")) * Decimal("100")
    return {
        "net_status": "complete",
        "reference_notional_npr": _money_value(FORWARD_REFERENCE_NOTIONAL_NPR),
        "quantity": quantity,
        "entry_fill_price": round(float(entry_fill), 4),
        "exit_fill_price": round(float(exit_fill), 4),
        "entry_notional_npr": _money_value(entry_notional),
        "exit_notional_npr": _money_value(exit_notional),
        "entry_fee_npr": _money_value(entry_cost.total),
        "exit_fee_npr": _money_value(exit_cost.total),
        "total_fees_npr": _money_value(entry_cost.total + exit_cost.total),
        "invested_npr": _money_value(invested),
        "net_proceeds_npr": _money_value(proceeds),
        "net_profit_npr": _money_value(net_profit),
        "net_return_pct": round(float(net_return), 4),
        "successful_net": net_profit > 0,
        "fee_model_version": (
            entry_cost.model_version
            if entry_cost.model_version == exit_cost.model_version
            else f"{entry_cost.model_version}|{exit_cost.model_version}"
        ),
    }


def _sell_net_comparison(
    reference_price: Any,
    next_open: Any,
    horizon_close: Any,
    early_exit_date: date,
    hold_exit_date: date,
) -> dict[str, Any]:
    """Compare exiting an existing hypothetical holding now versus after the horizon."""
    basis = _decimal_value(reference_price)
    early_open = _decimal_value(next_open)
    held_close = _decimal_value(horizon_close)
    if early_open is None or held_close is None:
        return {
            "net_status": "unavailable",
            "net_reason": "Missing valid early-exit or hold-period price",
        }
    if basis is None:
        basis = early_open

    quantity = int(FORWARD_REFERENCE_NOTIONAL_NPR // basis)
    if quantity < 1:
        return {
            "net_status": "unavailable",
            "net_reason": "NPR 100,000 reference holding cannot acquire one whole share",
        }

    slippage = FORWARD_SLIPPAGE_BPS / Decimal("10000")
    early_fill = early_open * (Decimal("1") - slippage)
    hold_fill = held_close * (Decimal("1") - slippage)
    early_notional = early_fill * quantity
    hold_notional = hold_fill * quantity
    model = NepalEquityTransactionCostModel()
    try:
        early_cost = model.calculate(early_notional, early_exit_date, "SELL")
        hold_cost = model.calculate(hold_notional, hold_exit_date, "SELL")
    except ValueError as exc:
        return {"net_status": "unavailable", "net_reason": str(exc)}

    early_proceeds = early_notional - early_cost.total
    hold_proceeds = hold_notional - hold_cost.total
    advantage = early_proceeds - hold_proceeds
    advantage_pct = advantage / FORWARD_REFERENCE_NOTIONAL_NPR * Decimal("100")
    return {
        "net_status": "complete",
        "reference_notional_npr": _money_value(FORWARD_REFERENCE_NOTIONAL_NPR),
        "quantity": quantity,
        "quantity_basis_price": round(float(basis), 4),
        "early_exit_fill_price": round(float(early_fill), 4),
        "hold_exit_fill_price": round(float(hold_fill), 4),
        "early_exit_fee_npr": _money_value(early_cost.total),
        "hold_exit_fee_npr": _money_value(hold_cost.total),
        "early_exit_net_proceeds_npr": _money_value(early_proceeds),
        "hold_exit_net_proceeds_npr": _money_value(hold_proceeds),
        "sell_now_advantage_npr": _money_value(advantage),
        "sell_now_advantage_pct_of_reference": round(float(advantage_pct), 4),
        "successful_exit_net": advantage > 0,
        "fee_model_version": (
            early_cost.model_version
            if early_cost.model_version == hold_cost.model_version
            else f"{early_cost.model_version}|{hold_cost.model_version}"
        ),
    }


def _json_compatible(value: Any) -> Any:
    """Convert NumPy values recursively before JSON persistence or API serialization."""
    if isinstance(value, np.generic):
        return _json_compatible(value.item())
    if isinstance(value, np.ndarray):
        return _json_compatible(value.tolist())
    if isinstance(value, dict):
        return {key: _json_compatible(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_compatible(item) for item in value]
    return value


def _update_forward_outcomes(db: Session) -> dict[str, int]:
    """Refresh forward results for stored BUY/SELL triggers as new bars arrive.

    BUY is measured from the next session's open to the close after each horizon.
    SELL assumes an existing holder could exit at the next session's open, then
    measures the price move they would have experienced by continuing to hold.
    """
    signal_rows = db.scalars(
        sa.select(Signal).where(
            Signal.provider == "research_score",
            Signal.model_source == "sector-stock-score-v1",
            Signal.signal_type.in_(("BUY_TRIGGER", "SELL_TRIGGER")),
        )
    ).all()
    if not signal_rows:
        return {
            "signals_evaluated": 0,
            "signals_reprocessed": 0,
            "horizon_results_completed": 0,
        }

    details_by_signal: dict[int, dict[str, Any]] = {}
    signals_to_update: list[Signal] = []
    for signal in signal_rows:
        try:
            parsed = json.loads(signal.rule_params or "{}")
        except (TypeError, ValueError):
            parsed = {}
        details = parsed if isinstance(parsed, dict) else {}
        details_by_signal[signal.id] = details
        performance = details.get("forward_performance")
        performance = performance if isinstance(performance, dict) else {}
        existing_outcomes = performance.get("outcomes")
        existing_outcomes = (
            existing_outcomes if isinstance(existing_outcomes, dict) else {}
        )
        all_horizons_final = all(
            isinstance(existing_outcomes.get(str(horizon)), dict)
            and existing_outcomes[str(horizon)].get("status") in {"complete", "review_required"}
            for horizon in FORWARD_HORIZONS
        )
        outcome_model_current = (
            performance.get("outcome_model_version") == FORWARD_OUTCOME_MODEL_VERSION
        )
        if not (all_horizons_final and outcome_model_current):
            signals_to_update.append(signal)

    if not signals_to_update:
        return {
            "signals_evaluated": len(signal_rows),
            "signals_reprocessed": 0,
            "horizon_results_completed": 0,
        }

    signal_ids = [signal.id for signal in signals_to_update]
    signal_scope = (
        sa.select(
            Signal.id.label("signal_id"),
            Signal.stock_id.label("stock_id"),
            Signal.date.label("signal_date"),
        )
        .where(Signal.id.in_(signal_ids))
        .subquery()
    )
    ranked_future = (
        sa.select(
            signal_scope.c.signal_id,
            Price.date.label("future_date"),
            Price.open.label("future_open"),
            Price.close.label("future_close"),
            sa.func.row_number()
            .over(
                partition_by=signal_scope.c.signal_id,
                order_by=Price.date,
            )
            .label("session_number"),
        )
        .join(
            Price,
            sa.and_(
                Price.stock_id == signal_scope.c.stock_id,
                Price.date > signal_scope.c.signal_date,
            ),
        )
        .subquery()
    )
    future_rows = db.execute(
        sa.select(
            ranked_future.c.signal_id,
            ranked_future.c.future_date,
            ranked_future.c.future_open,
            ranked_future.c.future_close,
            ranked_future.c.session_number,
        )
        .where(ranked_future.c.session_number <= max(FORWARD_HORIZONS))
        .order_by(ranked_future.c.signal_id, ranked_future.c.session_number)
    ).all()
    future_by_signal: dict[int, list[dict[str, Any]]] = {}
    for row in future_rows:
        future_by_signal.setdefault(int(row.signal_id), []).append(
            {
                "date": row.future_date.isoformat(),
                "open": float(row.future_open) if row.future_open is not None else None,
                "close": float(row.future_close) if row.future_close is not None else None,
            }
        )

    completed = 0
    for signal in signals_to_update:
        details = details_by_signal.get(signal.id, {})
        future = future_by_signal.get(signal.id, [])
        snapshot = details.get("snapshot")
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        previous_close = snapshot.get("close")
        flagged_gaps: list[dict[str, Any]] = []
        for bar in future:
            current_close = bar.get("close")
            if (
                isinstance(previous_close, int | float)
                and previous_close > 0
                and isinstance(current_close, int | float)
                and current_close > 0
            ):
                change_pct = (float(current_close) / float(previous_close) - 1.0) * 100.0
                if abs(change_pct) > DISCONTINUITY_THRESHOLD * 100.0:
                    flagged_gaps.append(
                        {
                            "date": bar["date"],
                            "previous_close": round(float(previous_close), 4),
                            "close": round(float(current_close), 4),
                            "change_pct": round(change_pct, 4),
                        }
                    )
            if isinstance(current_close, int | float) and current_close > 0:
                previous_close = current_close

        outcomes: dict[str, dict[str, Any]] = {}
        for horizon in FORWARD_HORIZONS:
            key = str(horizon)
            if len(future) < horizon:
                outcomes[key] = {
                    "status": "pending",
                    "available_future_sessions": len(future),
                    "required_future_sessions": horizon,
                }
                continue

            exit_bar = future[horizon - 1]
            horizon_gaps = [
                gap for gap in flagged_gaps if gap["date"] <= exit_bar["date"]
            ]
            if horizon_gaps:
                outcomes[key] = {
                    "status": "review_required",
                    "reason": (
                        "Raw close-to-close price discontinuity exceeded the "
                        "research review threshold; verify corporate action or source data."
                    ),
                    "flagged_price_gaps": horizon_gaps,
                }
                continue

            exit_close = exit_bar.get("close")
            if signal.signal_type == "BUY_TRIGGER":
                entry_open = future[0].get("open")
                if (
                    not isinstance(entry_open, int | float)
                    or entry_open <= 0
                    or not isinstance(exit_close, int | float)
                    or exit_close <= 0
                ):
                    outcomes[key] = {"status": "unavailable", "reason": "Missing valid OHLC prices"}
                    continue
                return_pct = (float(exit_close) / float(entry_open) - 1.0) * 100.0
                net_result = _buy_net_outcome(
                    entry_open,
                    exit_close,
                    date.fromisoformat(future[0]["date"]),
                    date.fromisoformat(exit_bar["date"]),
                )
                outcomes[key] = {
                    "status": "complete",
                    "entry_basis": "next_session_open",
                    "entry_date": future[0]["date"],
                    "entry_price": float(entry_open),
                    "exit_date": exit_bar["date"],
                    "exit_price": float(exit_close),
                    "gross_return_pct": round(return_pct, 4),
                    "successful": return_pct > 0,
                    **net_result,
                }
            else:
                exit_open = future[0].get("open")
                if (
                    not isinstance(exit_open, int | float)
                    or exit_open <= 0
                    or not isinstance(exit_close, int | float)
                    or exit_close <= 0
                ):
                    outcomes[key] = {"status": "unavailable", "reason": "Missing valid next-session open or forward close"}
                    continue
                holding_return_pct = (float(exit_close) / float(exit_open) - 1.0) * 100.0
                net_result = _sell_net_comparison(
                    snapshot.get("close"),
                    exit_open,
                    exit_close,
                    date.fromisoformat(future[0]["date"]),
                    date.fromisoformat(exit_bar["date"]),
                )
                outcomes[key] = {
                    "status": "complete",
                    "entry_basis": "next_session_open_assumed_exit",
                    "assumed_exit_date": future[0]["date"],
                    "assumed_exit_price": float(exit_open),
                    "comparison_date": exit_bar["date"],
                    "comparison_price": float(exit_close),
                    "holding_return_pct": round(holding_return_pct, 4),
                    "successful_exit": holding_return_pct < 0,
                    **net_result,
                }

        performance = {
            "method": (
                "BUY: next-session open to horizon close; gross price return plus an illustrative "
                "net result after Nepal broker commission, SEBON fee, DP transfer charges and "
                "5 bps slippage on each side. SELL: next-session-open exit proceeds compared with "
                "continued-hold exit proceeds, both net of sell-side fees and slippage. "
                "NPR 100,000 reference ticket; whole shares only."
            ),
            "outcome_model_version": FORWARD_OUTCOME_MODEL_VERSION,
            "execution_assumptions": {
                "reference_notional_npr": float(FORWARD_REFERENCE_NOTIONAL_NPR),
                "slippage_bps_per_side": float(FORWARD_SLIPPAGE_BPS),
                "fee_model": "effective-dated NEPSE broker commission + SEBON + DP charges",
                "excluded": [
                    "capital-gains tax",
                    "dividends and other corporate-action cash flows",
                    "market impact and liquidity constraints",
                    "broker-specific charges beyond the modeled schedule",
                ],
                "sell_comparison_is_counterfactual": True,
            },
            "horizons_trading_sessions": list(FORWARD_HORIZONS),
            "latest_forward_session": future[-1]["date"] if future else None,
            "corporate_action_adjusted": False,
            "price_gap_review_threshold_pct": round(DISCONTINUITY_THRESHOLD * 100.0, 2),
            "flagged_price_gaps": flagged_gaps,
            "outcomes": outcomes,
        }
        if details.get("forward_performance") != performance:
            details["forward_performance"] = performance
            signal.rule_params = json.dumps(details, default=str)
            completed += sum(1 for value in outcomes.values() if value.get("status") == "complete")

    return {
        "signals_evaluated": len(signal_rows),
        "signals_reprocessed": len(signals_to_update),
        "horizon_results_completed": completed,
    }


@router.get("/market-regime")
def market_regime(db: DbSession) -> dict:
    """NEPSE Index is context/benchmark only; it is never a stock signal."""
    service = StockSectorResearchService(db)
    return service.sector_ranking()["market_context"]


@router.get("/sectors")
def sector_ranking(db: DbSession) -> dict:
    """Rank sectors by member-stock median returns, breadth and NEPSE relative strength."""
    return StockSectorResearchService(db).sector_ranking()


@router.post("/signals/refresh")
def refresh_and_save_stock_signals(
    user: CurrentUser,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=300)] = 300,
) -> dict:
    """Run a full-universe stock scan and idempotently save one snapshot per stock/session."""
    eligible_universe_size = db.scalar(
        sa.select(sa.func.count())
        .select_from(Stock)
        .where(
            Stock.instrument_type == "ordinary",
            Stock.is_active.is_(True),
        )
    ) or 0
    scan_limit = max(limit, int(eligible_universe_size))
    scan = StockSectorResearchService(db).scan_stocks(limit=scan_limit)
    signal_rows = scan.get("signals", [])
    symbols = [str(item.get("symbol", "")).upper() for item in signal_rows]
    stocks = db.scalars(sa.select(Stock).where(Stock.symbol.in_(symbols))).all() if symbols else []
    stock_by_symbol = {item.symbol.upper(): item for item in stocks}

    saved = 0
    counts: dict[str, int] = {}
    for item in signal_rows:
        stock = stock_by_symbol.get(str(item.get("symbol", "")).upper())
        if stock is None:
            continue
        as_of = date.fromisoformat(str(item["as_of"]))
        signal_type = str(item.get("signal", "HOLD"))
        buy_score = int(item.get("buy_score", 0))
        sell_score = int(item.get("sell_score", 0))
        score_margin = int(item.get("score_margin", 0))
        indicators = item.get("indicators")
        indicators = indicators if isinstance(indicators, dict) else {}
        rule_params = {
            "model_version": "sector-stock-score-v1",
            "buy_score": buy_score,
            "sell_score": sell_score,
            "score_margin": score_margin,
            "score_type": "evidence points, not a probability",
            "score_model": item.get("score_model"),
            "market_context": item.get("market_context"),
            "sector_context": item.get("sector_context"),
            "data_freshness": item.get("data_freshness"),
            "data_quality": item.get("data_quality"),
            "lifecycle": item.get("lifecycle"),
            "signal_reason": item.get("signal_reason"),
            "snapshot": {
                "close": indicators.get("close"),
                "indicators": indicators,
                "confirmation_gates": item.get("confirmation_gates"),
                "confirmation_checks": item.get("confirmation_checks"),
                "smart_money_concepts": item.get("smart_money_concepts"),
                "price_action": item.get("price_action"),
                "reference_risk_reward_ratio": item.get("reference_risk_reward_ratio"),
            },
        }
        values = {
            "signal_type": signal_type,
            "value": float(score_margin) / 100.0,
            "confidence": None,
            "provider": "research_score",
            "model_source": "sector-stock-score-v1",
            "rule_params": json.dumps(_json_compatible(rule_params), default=str),
            "target_price": item.get("reference_target_level"),
            "take_profit": item.get("reference_target_level"),
            "stop_loss": item.get("reference_stop_level"),
            "updated_at": sa.func.now(),
        }
        key_values = {
            "stock_id": stock.id,
            "date": as_of,
            **values,
        }
        dialect_name = db.get_bind().dialect.name
        if dialect_name == "postgresql":
            pg_statement = pg_insert(Signal).values(**key_values)
            pg_statement = pg_statement.on_conflict_do_update(
                index_elements=["stock_id", "date", "signal_type", "provider", "model_source"],
                index_where=sa.text(
                    "provider = 'research_score' AND model_source = 'sector-stock-score-v1'"
                ),
                set_=values,
            )
            db.execute(pg_statement)
        elif dialect_name == "sqlite":
            sqlite_statement = sqlite_insert(Signal).values(**key_values)
            sqlite_statement = sqlite_statement.on_conflict_do_update(
                index_elements=["stock_id", "date", "signal_type", "provider", "model_source"],
                index_where=sa.text(
                    "provider = 'research_score' AND model_source = 'sector-stock-score-v1'"
                ),
                set_=values,
            )
            db.execute(sqlite_statement)
        else:
            existing = db.scalar(
                sa.select(Signal).where(
                    Signal.stock_id == stock.id,
                    Signal.date == as_of,
                    Signal.signal_type == signal_type,
                    Signal.provider == "research_score",
                    Signal.model_source == "sector-stock-score-v1",
                )
            )
            if existing is None:
                db.add(Signal(**key_values))
            else:
                for key, value in values.items():
                    setattr(existing, key, value)
        saved += 1
        counts[signal_type] = counts.get(signal_type, 0) + 1

    db.flush()
    # PostgreSQL/SQLite upserts execute as Core DML and do not necessarily
    # synchronize already-loaded ORM Signal instances. Expire the identity map
    # before reading the ledger so forward-outcome refresh always sees the
    # just-upserted scores and snapshot payloads, including repeated scans in
    # a reused Session.
    db.expire_all()
    outcome_refresh = _update_forward_outcomes(db)
    db.commit()
    buy_count = counts.get("BUY_TRIGGER", 0)
    sell_count = counts.get("SELL_TRIGGER", 0)
    display_signals = [
        {key: value for key, value in item.items() if key != "price_history_for_chart"}
        for item in signal_rows
    ]
    stocks_analyzed = int(scan.get("stocks_analyzed", 0))
    eligible_stocks = int(scan.get("eligible_stocks", eligible_universe_size))
    scan_coverage_pct = (
        round(stocks_analyzed / eligible_stocks * 100.0, 2)
        if eligible_stocks
        else 0.0
    )
    response = {
        "as_of": scan.get("as_of"),
        "market_context": scan.get("market_context"),
        "eligible_stocks": eligible_stocks,
        "stocks_analyzed": stocks_analyzed,
        "scan_coverage_pct": scan_coverage_pct,
        "analysis_failures": scan.get("analysis_failures", []),
        "snapshots_saved": saved,
        "signal_counts": counts,
        "buy_triggers_recorded": buy_count,
        "sell_triggers_recorded": sell_count,
        "trigger_records_updated": buy_count + sell_count,
        "outcome_refresh": outcome_refresh,
        "signals": display_signals,
        "provider": "research_score",
        "model_version": "sector-stock-score-v1",
        "value_semantics": "signed score margin divided by 100; not a probability",
    }
    return _json_compatible(response)


@router.get("/signals/history")
def get_saved_stock_signal_history(
    db: DbSession,
    symbol: str | None = None,
    triggers_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=10000)] = 1000,
) -> dict:
    """Retrieve persisted score-model signal snapshots without running a new scan."""
    query = (
        sa.select(Signal, Stock)
        .join(Stock, Signal.stock_id == Stock.id)
        .where(
            Signal.provider == "research_score",
            Signal.model_source == "sector-stock-score-v1",
        )
        .order_by(Signal.date.desc(), Signal.recorded_at.desc(), Stock.symbol, Signal.signal_type)
        .limit(limit)
    )
    if symbol:
        query = query.where(Stock.symbol == symbol.strip().upper())
    if triggers_only:
        query = query.where(Signal.signal_type.in_(("BUY_TRIGGER", "SELL_TRIGGER")))
    rows = db.execute(query).all()
    history = []
    for signal, stock in rows:
        try:
            score_details = json.loads(signal.rule_params or "{}")
        except (TypeError, ValueError):
            score_details = {}
        snapshot = score_details.get("snapshot")
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        history.append(
            {
                "date": signal.date.isoformat(),
                "recorded_at": signal.recorded_at.isoformat() if signal.recorded_at else None,
                "updated_at": signal.updated_at.isoformat() if signal.updated_at else None,
                "symbol": stock.symbol,
                "name": stock.name,
                "sector": stock.sector,
                "signal": signal.signal_type,
                "score_margin": round(float(signal.value) * 100, 2),
                "buy_score": score_details.get("buy_score"),
                "sell_score": score_details.get("sell_score"),
                "score_model": score_details.get("score_model"),
                "signal_reason": score_details.get("signal_reason"),
                "market_context": score_details.get("market_context"),
                "sector_context": score_details.get("sector_context"),
                "data_quality": score_details.get("data_quality"),
                "lifecycle": score_details.get("lifecycle"),
                "current_lifecycle": get_symbol_lifecycle(stock.symbol, last_price_date=signal.date),
                "snapshot": snapshot,
                "price_at_signal": snapshot.get("close"),
                "data_freshness": score_details.get("data_freshness"),
                "forward_performance": score_details.get("forward_performance", {}),
                "stop_reference": float(signal.stop_loss) if signal.stop_loss is not None else None,
                "target_reference": float(signal.target_price) if signal.target_price is not None else None,
                "record_id": signal.id,
            }
        )
    return {"count": len(history), "signals": history}


@router.get("/signals/performance")
def get_saved_stock_signal_performance(
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=10000)] = 5000,
) -> dict:
    """Aggregate gross and Nepal fee-aware BUY/SELL forward-test outcomes."""
    rows = db.scalars(
        sa.select(Signal)
        .where(
            Signal.provider == "research_score",
            Signal.model_source == "sector-stock-score-v1",
            Signal.signal_type.in_(("BUY_TRIGGER", "SELL_TRIGGER")),
        )
        .order_by(Signal.date.desc(), Signal.id.desc())
        .limit(limit)
    ).all()
    directions = ("BUY_TRIGGER", "SELL_TRIGGER")
    status_names = ("complete", "pending", "review_required", "unavailable", "not_recorded")
    gross_values: dict[str, dict[int, list[float]]] = {
        direction: {horizon: [] for horizon in FORWARD_HORIZONS}
        for direction in directions
    }
    gross_success: dict[str, dict[int, int]] = {
        direction: {horizon: 0 for horizon in FORWARD_HORIZONS}
        for direction in directions
    }
    net_values: dict[str, dict[int, list[float]]] = {
        direction: {horizon: [] for horizon in FORWARD_HORIZONS}
        for direction in directions
    }
    net_success: dict[str, dict[int, int]] = {
        direction: {horizon: 0 for horizon in FORWARD_HORIZONS}
        for direction in directions
    }
    net_auxiliary: dict[str, dict[int, list[float]]] = {
        direction: {horizon: [] for horizon in FORWARD_HORIZONS}
        for direction in directions
    }
    net_unavailable: dict[str, dict[int, int]] = {
        direction: {horizon: 0 for horizon in FORWARD_HORIZONS}
        for direction in directions
    }
    status_counts: dict[str, dict[int, dict[str, int]]] = {
        direction: {
            horizon: {status: 0 for status in status_names}
            for horizon in FORWARD_HORIZONS
        }
        for direction in directions
    }

    for signal in rows:
        try:
            details = json.loads(signal.rule_params or "{}")
        except (TypeError, ValueError):
            details = {}
        if not isinstance(details, dict):
            details = {}
        performance = details.get("forward_performance")
        performance = performance if isinstance(performance, dict) else {}
        outcomes = performance.get("outcomes")
        outcomes = outcomes if isinstance(outcomes, dict) else {}

        for horizon in FORWARD_HORIZONS:
            outcome = outcomes.get(str(horizon))
            status = (
                str(outcome.get("status") or "not_recorded")
                if isinstance(outcome, dict)
                else "not_recorded"
            )
            if status not in status_names:
                status = "not_recorded"
            status_counts[signal.signal_type][horizon][status] += 1

            if status != "complete" or not isinstance(outcome, dict):
                continue
            if signal.signal_type == "BUY_TRIGGER":
                gross_result = outcome.get("gross_return_pct")
                gross_was_successful = outcome.get("successful") is True
                net_result = outcome.get("net_return_pct")
                net_was_successful = outcome.get("successful_net") is True
                auxiliary_result = outcome.get("total_fees_npr")
            else:
                gross_result = outcome.get("holding_return_pct")
                gross_was_successful = outcome.get("successful_exit") is True
                net_result = outcome.get("sell_now_advantage_pct_of_reference")
                net_was_successful = outcome.get("successful_exit_net") is True
                auxiliary_result = outcome.get("sell_now_advantage_npr")

            if isinstance(gross_result, int | float):
                gross_values[signal.signal_type][horizon].append(float(gross_result))
                if gross_was_successful:
                    gross_success[signal.signal_type][horizon] += 1
            if outcome.get("net_status") == "complete" and isinstance(net_result, int | float):
                net_values[signal.signal_type][horizon].append(float(net_result))
                if net_was_successful:
                    net_success[signal.signal_type][horizon] += 1
                if isinstance(auxiliary_result, int | float):
                    net_auxiliary[signal.signal_type][horizon].append(float(auxiliary_result))
            else:
                net_unavailable[signal.signal_type][horizon] += 1

    horizons: dict[str, dict[str, dict[str, Any]]] = {}
    for horizon in FORWARD_HORIZONS:
        by_direction: dict[str, dict[str, Any]] = {}
        for signal_type, key in (("BUY_TRIGGER", "buy"), ("SELL_TRIGGER", "sell")):
            gross = gross_values[signal_type][horizon]
            net = net_values[signal_type][horizon]
            auxiliary = net_auxiliary[signal_type][horizon]
            gross_count = len(gross)
            net_count = len(net)
            gross_average = sum(gross) / gross_count if gross_count else None
            net_average = sum(net) / net_count if net_count else None
            gross_rate = (
                gross_success[signal_type][horizon] / gross_count * 100.0
                if gross_count
                else None
            )
            net_rate = (
                net_success[signal_type][horizon] / net_count * 100.0
                if net_count
                else None
            )
            counts = status_counts[signal_type][horizon]
            shared_status = {
                "completed_outcomes": counts["complete"],
                "pending_samples": counts["pending"],
                "review_required_samples": counts["review_required"],
                "unavailable_samples": counts["unavailable"],
                "not_recorded_samples": counts["not_recorded"],
                "net_unavailable_samples": net_unavailable[signal_type][horizon],
            }
            if signal_type == "BUY_TRIGGER":
                by_direction[key] = {
                    "samples": gross_count,
                    "average_gross_return_pct": round(gross_average, 4)
                    if gross_average is not None
                    else None,
                    "positive_return_rate_pct": round(gross_rate, 2)
                    if gross_rate is not None
                    else None,
                    "net_samples": net_count,
                    "average_net_return_pct": round(net_average, 4)
                    if net_average is not None
                    else None,
                    "net_positive_return_rate_pct": round(net_rate, 2)
                    if net_rate is not None
                    else None,
                    "average_total_fees_npr": round(sum(auxiliary) / len(auxiliary), 2)
                    if auxiliary
                    else None,
                    **shared_status,
                }
            else:
                by_direction[key] = {
                    "samples": gross_count,
                    "average_subsequent_holding_return_pct": round(gross_average, 4)
                    if gross_average is not None
                    else None,
                    "favorable_exit_rate_pct": round(gross_rate, 2)
                    if gross_rate is not None
                    else None,
                    "net_comparison_samples": net_count,
                    "average_sell_now_advantage_pct_of_reference": round(net_average, 4)
                    if net_average is not None
                    else None,
                    "net_favorable_exit_rate_pct": round(net_rate, 2)
                    if net_rate is not None
                    else None,
                    "average_sell_now_advantage_npr": round(sum(auxiliary) / len(auxiliary), 2)
                    if auxiliary
                    else None,
                    **shared_status,
                }
        horizons[str(horizon)] = by_direction

    return {
        "model_version": "sector-stock-score-v1",
        "forward_outcome_model_version": FORWARD_OUTCOME_MODEL_VERSION,
        "records_included": len(rows),
        "buy_trigger_count": sum(1 for row in rows if row.signal_type == "BUY_TRIGGER"),
        "sell_trigger_count": sum(1 for row in rows if row.signal_type == "SELL_TRIGGER"),
        "horizons": horizons,
        "interpretation": {
            "buy": (
                "Gross next-session-open to horizon-close price return is retained. "
                "Net return uses a hypothetical NPR 100,000 whole-share position, "
                "5 bps slippage per side and effective-dated broker, SEBON and DP charges."
            ),
            "sell": (
                "Gross subsequent-holding return is retained. Net comparison estimates "
                "the proceeds advantage of selling at the next-session open versus selling "
                "at the horizon close for an illustrative existing holding."
            ),
            "net_model_excludes": [
                "capital-gains tax",
                "dividends and other corporate-action cash flows",
                "market impact and liquidity constraints",
                "broker-specific charges beyond the modeled schedule",
            ],
            "sell_net_is_counterfactual": True,
            "corporate_action_adjusted": False,
            "data_warning": (
                "Stored NEPSE OHLC prices are raw and not corporate-action adjusted. Horizons "
                "containing a close-to-close discontinuity above the 15% review threshold are "
                "excluded until corporate actions or source data are verified."
            ),
            "not_a_probability": True,
        },
    }


@router.get("/validation/universe")
def get_universe_score_validation(
    user: CurrentUser,
    db: DbSession,
    sector: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0, le=500)] = 0,
    min_samples: Annotated[int, Query(ge=1, le=50)] = 5,
) -> dict:
    """Rank a bounded stock cohort using chronological score-model holdout results."""
    try:
        return UniverseScoreValidationService(db).run(
            sector=sector,
            limit=limit,
            offset=offset,
            min_samples=min_samples,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _validation_run_summary(row: ResearchValidationRun) -> dict[str, Any]:
    """Return run metadata without embedding the potentially large result payload."""
    return {
        "run_id": row.id,
        "model_version": row.model_version,
        "validation_method": (
            row.parameters.get("validation_method", "chronological_holdout")
            if isinstance(row.parameters, dict)
            else "chronological_holdout"
        ),
        "sector_filter": row.sector_filter,
        "requested_limit": row.requested_limit,
        "requested_offset": row.requested_offset,
        "min_samples": row.min_samples,
        "status": row.status,
        "symbols_analyzed": row.symbols_analyzed,
        "rank_eligible_symbols": row.rank_eligible_symbols,
        "latest_price_date": row.latest_price_date.isoformat()
        if row.latest_price_date
        else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "error_message": row.error_message,
    }


@router.post("/validation/universe/runs")
def create_universe_score_validation_run(
    user: CurrentUser,
    db: DbSession,
    sector: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0, le=500)] = 0,
    min_samples: Annotated[int, Query(ge=1, le=50)] = 5,
) -> dict:
    """Run and persist a reproducible universe score-model validation."""
    normalized_sector = sector.strip() if sector and sector.strip() else None
    parameters: dict[str, Any] = {
        "sector": normalized_sector,
        "limit": limit,
        "offset": offset,
        "min_samples": min_samples,
    }
    row = ResearchValidationRun(
        user_id=user.id,
        model_version="sector-stock-score-v1",
        sector_filter=normalized_sector,
        requested_limit=limit,
        requested_offset=offset,
        min_samples=min_samples,
        status="running",
        parameters=parameters,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    run_id = row.id

    try:
        result = UniverseScoreValidationService(db).run(
            sector=normalized_sector,
            limit=limit,
            offset=offset,
            min_samples=min_samples,
        )
        completed_row = db.get(ResearchValidationRun, run_id)
        if completed_row is None:
            raise RuntimeError("Validation run audit record disappeared during execution")
        completed_row.status = "success"
        completed_row.symbols_analyzed = int(result.get("symbols_analyzed", 0) or 0)
        completed_row.rank_eligible_symbols = int(result.get("rank_eligible_symbols", 0) or 0)
        latest_price_date = result.get("latest_price_date_in_cohort")
        completed_row.latest_price_date = (
            date.fromisoformat(str(latest_price_date)) if latest_price_date else None
        )
        completed_row.result = result
        completed_row.completed_at = datetime.now(UTC)
        db.commit()
        db.refresh(completed_row)
        return {
            **_validation_run_summary(completed_row),
            "result": result,
        }
    except Exception as exc:
        db.rollback()
        failed_row = db.get(ResearchValidationRun, run_id)
        if failed_row is not None:
            failed_row.status = "failed"
            failed_row.error_message = str(exc)[:2000]
            failed_row.completed_at = datetime.now(UTC)
            db.commit()
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        raise HTTPException(
            status_code=500,
            detail=f"Validation run {run_id} failed; inspect its saved run record.",
        ) from exc


@router.post("/validation/universe/walk-forward/runs")
def create_universe_walk_forward_validation_run(
    user: CurrentUser,
    db: DbSession,
    sector: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=500)] = 0,
    min_samples: Annotated[int, Query(ge=1, le=50)] = 5,
    folds: Annotated[int, Query(ge=3, le=5)] = 3,
    initial_train_fraction: Annotated[float, Query(ge=0.40, le=0.70)] = 0.50,
) -> dict:
    """Run and persist an expanding multi-fold OOS evaluation of frozen rules."""
    normalized_sector = sector.strip() if sector and sector.strip() else None
    parameters: dict[str, Any] = {
        "validation_method": "expanding_walk_forward_fixed_rule",
        "sector": normalized_sector,
        "limit": limit,
        "offset": offset,
        "min_samples": min_samples,
        "folds": folds,
        "initial_train_fraction": initial_train_fraction,
    }
    row = ResearchValidationRun(
        user_id=user.id,
        model_version="sector-stock-score-v1",
        sector_filter=normalized_sector,
        requested_limit=limit,
        requested_offset=offset,
        min_samples=min_samples,
        status="running",
        parameters=parameters,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    run_id = row.id

    try:
        result = UniverseScoreValidationService(db).walk_forward(
            sector=normalized_sector,
            limit=limit,
            offset=offset,
            min_samples=min_samples,
            folds=folds,
            initial_train_fraction=initial_train_fraction,
        )
        completed_row = db.get(ResearchValidationRun, run_id)
        if completed_row is None:
            raise RuntimeError("Walk-forward validation audit record disappeared during execution")
        completed_row.status = "success"
        completed_row.symbols_analyzed = int(result.get("symbols_analyzed", 0) or 0)
        completed_row.rank_eligible_symbols = int(result.get("rank_eligible_symbols", 0) or 0)
        latest_price_date = result.get("latest_price_date_in_cohort")
        completed_row.latest_price_date = (
            date.fromisoformat(str(latest_price_date)) if latest_price_date else None
        )
        completed_row.result = result
        completed_row.completed_at = datetime.now(UTC)
        db.commit()
        db.refresh(completed_row)
        return {
            **_validation_run_summary(completed_row),
            "result": result,
        }
    except Exception as exc:
        db.rollback()
        failed_row = db.get(ResearchValidationRun, run_id)
        if failed_row is not None:
            failed_row.status = "failed"
            failed_row.error_message = str(exc)[:2000]
            failed_row.completed_at = datetime.now(UTC)
            db.commit()
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        raise HTTPException(
            status_code=500,
            detail=f"Walk-forward validation run {run_id} failed; inspect its saved run record.",
        ) from exc


@router.get("/validation/universe/runs")
def list_universe_score_validation_runs(
    user: CurrentUser,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=500)] = 0,
) -> dict:
    """List the current user's persisted validation run history."""
    query = (
        sa.select(ResearchValidationRun)
        .where(ResearchValidationRun.user_id == user.id)
        .order_by(
            ResearchValidationRun.started_at.desc(),
            ResearchValidationRun.id.desc(),
        )
        .offset(offset)
        .limit(limit)
    )
    rows = db.scalars(query).all()
    total = db.scalar(
        sa.select(sa.func.count())
        .select_from(ResearchValidationRun)
        .where(ResearchValidationRun.user_id == user.id)
    ) or 0
    return {
        "count": int(total),
        "limit": limit,
        "offset": offset,
        "runs": [_validation_run_summary(row) for row in rows],
    }


@router.get("/validation/universe/runs/{run_id}")
def get_universe_score_validation_run(
    run_id: int,
    user: CurrentUser,
    db: DbSession,
) -> dict:
    """Retrieve a saved validation result owned by the current user."""
    row = db.scalar(
        sa.select(ResearchValidationRun).where(
            ResearchValidationRun.id == run_id,
            ResearchValidationRun.user_id == user.id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Validation run not found")
    return {
        **_validation_run_summary(row),
        "parameters": row.parameters,
        "result": row.result,
    }


@router.get("/stocks/{symbol}")
def stock_research(symbol: str, db: DbSession) -> dict:
    """Detailed technical trigger, market/sector confirmation and historical event study."""
    try:
        return StockSectorResearchService(db).analyze_stock(symbol)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/signals")
def scan_stock_signals(
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=300)] = 100,
    include_charts: bool = False,
) -> dict:
    """Scan eligible ordinary shares; omit bulky chart history unless explicitly requested."""
    result = StockSectorResearchService(db).scan_stocks(limit=limit)
    if not include_charts:
        for item in result.get("signals", []):
            item.pop("price_history_for_chart", None)
    return _json_compatible(result)



def _start_automation_run(
    db: Session,
    *,
    job_type: str,
    run_key: str | None = None,
    batch_offset: int | None = None,
) -> int:
    """Commit a running audit row before potentially long import or scan work."""
    row = AutomationRun(
        job_type=job_type,
        status="running",
        run_key=run_key,
        batch_offset=batch_offset,
        started_at=datetime.now(UTC),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row.id


def _finish_automation_run(
    db: Session,
    run_id: int,
    *,
    status: str,
    records_processed: int = 0,
    records_inserted: int = 0,
    records_updated: int = 0,
    summary: dict[str, Any] | None = None,
    error_category: str | None = None,
    error_message: str | None = None,
) -> AutomationRun:
    """Finalize a previously committed running row without exposing credentials."""
    row = db.get(AutomationRun, run_id)
    if row is None:
        raise ValueError(f"Automation run {run_id} was not found")
    row.status = status
    row.completed_at = datetime.now(UTC)
    row.records_processed = records_processed
    row.records_inserted = records_inserted
    row.records_updated = records_updated
    row.summary = summary
    row.error_category = error_category
    row.error_message = error_message[:1000] if error_message else None
    db.commit()
    db.refresh(row)
    return row


def _verify_github_actions_oidc_token(token: str) -> bool:
    """Accept only this repository's scan workflow on main and approved trigger types."""
    try:
        signing_key = _github_actions_jwks.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=GITHUB_ACTIONS_OIDC_AUDIENCE,
            issuer=GITHUB_ACTIONS_OIDC_ISSUER,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except (PyJWKClientError, PyJWTError, OSError, TimeoutError) as exc:
        # Log only the exception class. Never log the JWT or its payload.
        logger.warning("GitHub Actions OIDC verification failed: %s", type(exc).__name__)
        return False

    checks = {
        "repository": claims.get("repository") == GITHUB_ACTIONS_REPOSITORY,
        "repository_id": str(claims.get("repository_id")) == GITHUB_ACTIONS_REPOSITORY_ID,
        "repository_owner_id": str(claims.get("repository_owner_id")) == GITHUB_ACTIONS_OWNER_ID,
        "workflow_ref": claims.get("workflow_ref") == GITHUB_ACTIONS_WORKFLOW_REF,
        "ref": claims.get("ref") == "refs/heads/main",
        "event_name": claims.get("event_name") in {"schedule", "workflow_dispatch", "workflow_run"},
    }
    failed_checks = [name for name, passed in checks.items() if not passed]
    if failed_checks:
        # Field names are sufficient to diagnose configuration mismatches;
        # claim values and credentials are deliberately not written to logs.
        logger.warning("GitHub Actions OIDC claim mismatch: %s", ",".join(failed_checks))
        return False
    return True


def _require_signal_automation_token(
    token: Annotated[str | None, Header(alias="X-Automation-Token")] = None,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> None:
    """Authenticate the private static key or this repository's GitHub Actions OIDC identity."""
    if authorization and authorization.startswith("Bearer "):
        oidc_token = authorization.removeprefix("Bearer ").strip()
        if oidc_token and _verify_github_actions_oidc_token(oidc_token):
            return

    expected = settings.signal_automation_token
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Signal automation is not configured on this API service.",
        )
    if token is None or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Invalid automation credentials.")


@router.post("/automation/import-batch")
def automation_import_market_data(
    db: DbSession,
    _authorized: Annotated[None, Depends(_require_signal_automation_token)],
    offset: Annotated[int, Query(ge=0)] = 0,
    batch_size: Annotated[int, Query(ge=1, le=10)] = 10,
    start_date: str | None = None,
    end_date: str | None = None,
    run_id: Annotated[str | None, Header(alias="X-Automation-Run-ID")] = None,
) -> dict[str, Any]:
    """Import one bounded batch and persist its ingestion result in the audit history."""
    run_key = run_id.strip()[:120] if run_id else None
    audit_run_id = _start_automation_run(
        db,
        job_type="market_data_import",
        run_key=run_key,
        batch_offset=offset,
    )
    importer = NepalMarketDataImporter(session=db)
    try:
        result = importer.sync_equities(
            offset=offset,
            batch_size=batch_size,
            start_date=start_date,
            end_date=end_date,
            automation_run_id=audit_run_id,
        )
        index_result = None
        if offset == 0:
            index_result = importer.sync_nepse_index(
                start_date=start_date,
                end_date=end_date,
            )
            result["index_sync"] = index_result

        requested = int(result.get("symbols_requested", 0))
        succeeded = int(result.get("symbols_succeeded", 0))
        errors = result.get("errors", [])
        source_latest_dates = result.get("source_latest_dates", {})
        source_latest_dates = (
            source_latest_dates if isinstance(source_latest_dates, dict) else {}
        )
        download_error_symbols = sorted(
            {
                str(error.get("symbol")).strip().upper()
                for error in errors
                if isinstance(error, dict) and error.get("symbol")
            }
        ) if isinstance(errors, list) else []
        source_date_unavailable_symbols = sorted(
            str(symbol).strip().upper()
            for symbol, source_date in source_latest_dates.items()
            if not source_date
        )
        complete = not errors and requested == succeeded
        audit = _finish_automation_run(
            db,
            audit_run_id,
            status="success" if complete else "failed",
            records_processed=int(result.get("rows_fetched", 0)),
            records_inserted=int(result.get("rows_inserted", 0)),
            records_updated=int(result.get("rows_updated", 0)),
            summary={
                "batch_size": batch_size,
                "symbols_requested": requested,
                "symbols_succeeded": succeeded,
                "catalogue_symbols_count": int(
                    result.get("catalogue_symbols_count", requested)
                ),
                # Include enough immutable context to reconcile a timed-out POST
                # from read-only audit history without replaying a committed batch.
                "catalogue_symbols": result.get("catalogue_symbols", []),
                "symbols": result.get("symbols", []),
                "source_latest_dates": source_latest_dates,
                "download_error_symbols": download_error_symbols,
                "source_date_unavailable_symbols": source_date_unavailable_symbols,
                "full_history_backfill_symbols": result.get(
                    "full_history_backfill_symbols", []
                ),
                "source_latest_index_date": (
                    index_result.get("source_latest_date")
                    if isinstance(index_result, dict)
                    else None
                ),
                "rows_rejected": int(result.get("rows_rejected", 0)),
                "start_date": start_date,
                "end_date": end_date,
                "index_records_inserted": (
                    int(index_result.get("inserted", 0))
                    if isinstance(index_result, dict)
                    else 0
                ),
                "error_count": len(errors) if isinstance(errors, list) else 0,
            },
            error_category="MarketDataImportIncomplete" if not complete else None,
        )
        result["automation_run_id"] = audit.id
        if not complete:
            raise HTTPException(
                status_code=502,
                detail="Market-data batch incomplete; inspect automation run history.",
            )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        _finish_automation_run(
            db,
            audit_run_id,
            status="failed",
            summary={"batch_size": batch_size, "start_date": start_date, "end_date": end_date},
            error_category=type(exc).__name__,
        )
        raise
    finally:
        importer.close()


@router.post("/automation/scan")
def automation_run_market_scan(
    db: DbSession,
    _authorized: Annotated[None, Depends(_require_signal_automation_token)],
    run_id: Annotated[str | None, Header(alias="X-Automation-Run-ID")] = None,
) -> dict[str, Any]:
    """Run the full-universe scan and persist its outcome in the automation audit history."""
    run_key = run_id.strip()[:120] if run_id else None
    audit_run_id = _start_automation_run(
        db,
        job_type="signal_scan",
        run_key=run_key,
    )
    try:
        result = refresh_and_save_stock_signals(user=None, db=db, limit=300)  # type: ignore[arg-type]
        counts = result.get("signal_counts", {})
        counts = counts if isinstance(counts, dict) else {}
        eligible = int(result.get("eligible_stocks", result.get("stocks_analyzed", 0)))
        analyzed = int(result.get("stocks_analyzed", 0))
        snapshots_saved = int(result.get("snapshots_saved", 0))
        coverage_pct = (
            round(analyzed / eligible * 100.0, 2)
            if eligible
            else 0.0
        )
        snapshot_coverage_pct = (
            round(snapshots_saved / eligible * 100.0, 2)
            if eligible
            else 0.0
        )
        scan_complete = (
            eligible > 0
            and analyzed == eligible
            and snapshots_saved == analyzed
        )
        failures = result.get("analysis_failures", [])
        failures = failures if isinstance(failures, list) else []
        audit = _finish_automation_run(
            db,
            audit_run_id,
            status="success" if scan_complete else "failed",
            records_processed=analyzed,
            summary={
                "as_of": result.get("as_of"),
                "eligible_stocks": eligible,
                "stocks_analyzed": analyzed,
                "scan_coverage_pct": coverage_pct,
                "snapshot_coverage_pct": snapshot_coverage_pct,
                "analysis_failure_count": len(failures),
                "analysis_failures": failures[:100],
                "snapshots_saved": snapshots_saved,
                "signal_counts": counts,
                "outcome_refresh": result.get("outcome_refresh", {}),
                "model_version": result.get("model_version"),
            },
            error_category=(
                None
                if scan_complete
                else "PartialScan"
                if analyzed < eligible
                else "SnapshotPersistenceGap"
                if snapshots_saved < analyzed
                else "EmptyScan"
            ),
        )
        result["scan_complete"] = scan_complete
        result["scan_coverage_pct"] = coverage_pct
        result["snapshot_coverage_pct"] = snapshot_coverage_pct
        result["automation_run_id"] = audit.id
        if not scan_complete:
            raise HTTPException(
                status_code=502,
                detail=(
                    "Full-universe scan incomplete: "
                    f"{analyzed}/{eligible} active ordinary shares analyzed and "
                    f"{snapshots_saved} snapshots saved. "
                    "Inspect automation run history for per-symbol failures."
                ),
            )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        _finish_automation_run(
            db,
            audit_run_id,
            status="failed",
            error_category=type(exc).__name__,
        )
        raise


def _warm_latest_universe_trust(db: Session) -> dict[str, Any]:
    """Persist current point-in-time trust for every active ordinary share before feature work."""
    latest_price = (
        sa.select(
            Price.stock_id.label("stock_id"),
            sa.func.max(Price.date).label("latest_date"),
        )
        .group_by(Price.stock_id)
        .subquery()
    )
    rows = db.execute(
        sa.select(Stock.symbol, latest_price.c.latest_date)
        .join(latest_price, latest_price.c.stock_id == Stock.id)
        .where(
            Stock.is_active.is_(True),
            Stock.instrument_type == "ordinary",
        )
        .order_by(Stock.symbol.asc())
    ).all()

    quality = DataQualityService(session=db)
    trust_scores: list[float] = []
    evaluated = 0
    safe_count = 0
    latest_dates: list[date] = []
    for symbol, latest_date in rows:
        result = quality.evaluate_symbol_date(
            str(symbol),
            latest_date.isoformat(),
            session=db,
            persist=False,
        )
        evaluated += 1
        trust_score = float(result.get("trust_score") or 0.0)
        trust_scores.append(trust_score)
        if bool(result.get("safe")):
            safe_count += 1
        latest_dates.append(latest_date)

    # The caller-owned transaction makes the warm-up one coherent checkpoint.
    db.commit()
    mode = quality.get_system_mode()
    return {
        "eligible_symbols": len(rows),
        "trust_records_evaluated": evaluated,
        "safe_symbols": safe_count,
        "unsafe_symbols": evaluated - safe_count,
        "average_trust_score": (
            round(sum(trust_scores) / len(trust_scores), 4) if trust_scores else None
        ),
        "latest_price_date": max(latest_dates).isoformat() if latest_dates else None,
        "system_mode": mode.get("mode"),
        "unsafe_ratio": mode.get("unsafe_ratio"),
    }


@router.post("/automation/features")
def automation_prepare_features(
    db: DbSession,
    _authorized: Annotated[None, Depends(_require_signal_automation_token)],
    run_id: Annotated[str | None, Header(alias="X-Automation-Run-ID")] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    batch_size: Annotated[int, Query(ge=1, le=20)] = 10,
    start_date: str | None = None,
    end_date: str | None = None,
    warmup: bool = False,
) -> dict[str, Any]:
    """Prepare trust and persisted features in bounded, auditable symbol batches.

    The first batch can warm current trust across the universe. Feature generation
    remains subject to the existing SAFE_MODE gate and never writes placeholder rows.
    """
    if warmup and offset != 0:
        raise HTTPException(
            status_code=400,
            detail="Universe trust warm-up is only allowed on the first batch (offset=0).",
        )

    eligible_filter = (
        Stock.is_active.is_(True),
        Stock.instrument_type == "ordinary",
    )
    eligible_symbols = int(
        db.scalar(sa.select(sa.func.count(Stock.id)).where(*eligible_filter)) or 0
    )
    symbols = list(
        db.scalars(
            sa.select(Stock.symbol)
            .where(*eligible_filter)
            .order_by(Stock.symbol.asc())
            .offset(offset)
            .limit(batch_size)
        ).all()
    )
    if not symbols:
        return {
            "eligible_symbols": eligible_symbols,
            "offset": offset,
            "batch_size": batch_size,
            "symbols_requested": 0,
            "symbols_succeeded": 0,
            "batch_complete": offset >= eligible_symbols,
            "feature_generation_skipped": False,
            "message": "No symbols in this batch.",
        }

    run_key = run_id.strip()[:120] if run_id else None
    audit_run_id = _start_automation_run(
        db,
        job_type="feature_preparation",
        run_key=run_key,
        batch_offset=offset,
    )
    warmup_summary: dict[str, Any] | None = None
    try:
        if warmup:
            warmup_summary = _warm_latest_universe_trust(db)

        feature_result = FeatureService(session=db).compute_features_multi_stock(
            symbols,
            start_date=start_date,
            end_date=end_date,
        )
        errors = feature_result.get("errors", [])
        errors = errors if isinstance(errors, list) else []
        requested = int(feature_result.get("symbols_requested", len(symbols)))
        succeeded = int(feature_result.get("symbols_succeeded", 0))
        feature_skipped = bool(feature_result.get("feature_generation_skipped", False))
        complete = (
            requested == len(symbols)
            and succeeded == requested
            and not errors
            and not feature_skipped
        )
        batch_complete = offset + len(symbols) >= eligible_symbols
        summary = {
            "eligible_symbols": eligible_symbols,
            "offset": offset,
            "batch_size": batch_size,
            "symbols": symbols,
            "symbols_requested": requested,
            "symbols_succeeded": succeeded,
            "start_date": start_date,
            "end_date": end_date,
            "trust_warmup": warmup_summary,
            "feature_generation": feature_result,
            "batch_complete": batch_complete,
        }
        audit = _finish_automation_run(
            db,
            audit_run_id,
            status="success" if complete else "failed",
            records_processed=(
                int(feature_result.get("total_processed_dates", 0))
                + int(feature_result.get("trust_records_evaluated", 0))
            ),
            records_inserted=int(feature_result.get("total_inserted_rows", 0)),
            records_updated=int(feature_result.get("trust_records_evaluated", 0)),
            summary=summary,
            error_category=(
                None
                if complete
                else "SafeModeWarmup"
                if feature_skipped
                else "FeaturePreparationPartial"
            ),
        )
        response = {
            **summary,
            "feature_generation_skipped": feature_skipped,
            "automation_run_id": audit.id,
        }
        if not complete:
            if feature_skipped:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Latest-session trust warm-up left the platform in SAFE_MODE. "
                        "Historical feature generation is blocked; inspect the trust "
                        "diagnostics and data-quality history before retrying."
                    ),
                )
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Feature preparation incomplete for offset {offset}: "
                    f"{succeeded}/{requested} symbols succeeded. "
                    "Inspect automation history for per-symbol errors."
                ),
            )
        return response
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        _finish_automation_run(
            db,
            audit_run_id,
            status="failed",
            summary={
                "eligible_symbols": eligible_symbols,
                "offset": offset,
                "batch_size": batch_size,
                "symbols": symbols,
                "trust_warmup": warmup_summary,
            },
            error_category=type(exc).__name__,
            error_message=str(exc),
        )
        raise


def _source_catalogue_diagnostics(db: Session) -> dict[str, Any]:
    """Reconcile the latest automated source catalogue against imported stock history."""
    latest_import = db.scalars(
        sa.select(AutomationRun)
        .where(AutomationRun.job_type == "market_data_import")
        .order_by(AutomationRun.started_at.desc(), AutomationRun.id.desc())
        .limit(1)
    ).first()
    if latest_import is None:
        return {
            "available": False,
            "status": "not_yet_recorded",
            "message": "No automated market-data import has been recorded yet.",
        }

    if latest_import.run_key:
        workflow_runs = db.scalars(
            sa.select(AutomationRun)
            .where(
                AutomationRun.job_type == "market_data_import",
                AutomationRun.run_key == latest_import.run_key,
            )
            .order_by(AutomationRun.started_at.asc(), AutomationRun.id.asc())
        ).all()
    else:
        workflow_runs = [latest_import]
    workflow_run_ids = {int(run.id) for run in workflow_runs}

    ingestion_rows = db.scalars(
        sa.select(IngestionLog)
        .where(IngestionLog.source == "nepal-market-data")
        .order_by(IngestionLog.started_at.desc(), IngestionLog.id.desc())
        .limit(1000)
    ).all()
    audit_payloads: list[dict[str, Any]] = []
    for ingestion in ingestion_rows:
        try:
            payload = json.loads(ingestion.errors or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        raw_run_id = payload.get("automation_run_id")
        if not isinstance(raw_run_id, int | str):
            continue
        try:
            linked_run_id = int(raw_run_id)
        except ValueError:
            continue
        if (
            linked_run_id in workflow_run_ids
            and payload.get("audit_version") in {2, 3}
        ):
            audit_payloads.append(payload)

    if not audit_payloads:
        return {
            "available": False,
            "status": "awaiting_version_2_audit",
            "workflow_run_id": latest_import.run_key,
            "latest_import_started_at": (
                latest_import.started_at.isoformat() if latest_import.started_at else None
            ),
            "message": (
                "The latest import predates per-symbol source auditing. "
                "The next automated import will record catalogue membership and "
                "per-symbol source dates."
            ),
        }

    catalogue_symbols: set[str] = set()
    full_history_backfill_symbols: set[str] = set()
    # Audit payloads are read newest-first. Keep the latest observed attempt
    # for each symbol so a transient failed retry does not permanently poison
    # the final source status after a later successful re-import.
    latest_symbol_attempt: dict[str, dict[str, Any]] = {}
    for payload in audit_payloads:
        raw_catalogue = payload.get("catalogue_symbols")
        if isinstance(raw_catalogue, list):
            catalogue_symbols.update(
                str(symbol).strip().upper()
                for symbol in raw_catalogue
                if isinstance(symbol, str) and symbol.strip()
            )
        raw_backfills = payload.get("full_history_backfill_symbols")
        if isinstance(raw_backfills, list):
            full_history_backfill_symbols.update(
                str(symbol).strip().upper()
                for symbol in raw_backfills
                if isinstance(symbol, str) and symbol.strip()
            )

        raw_processed = payload.get("processed_symbols")
        processed_in_attempt = (
            {
                str(symbol).strip().upper()
                for symbol in raw_processed
                if isinstance(symbol, str) and symbol.strip()
            }
            if isinstance(raw_processed, list)
            else set()
        )
        raw_dates = payload.get("source_latest_dates")
        dates_in_attempt = (
            {
                str(symbol).strip().upper(): source_date
                for symbol, source_date in raw_dates.items()
                if isinstance(symbol, str) and symbol.strip()
            }
            if isinstance(raw_dates, dict)
            else {}
        )
        raw_errors = payload.get("download_errors")
        download_errors_in_attempt = (
            {
                str(error.get("symbol", "")).strip().upper()
                for error in raw_errors
                if isinstance(error, dict) and error.get("symbol")
            }
            if isinstance(raw_errors, list)
            else set()
        )
        attempted_symbols = (
            processed_in_attempt
            | set(dates_in_attempt)
            | download_errors_in_attempt
        )
        for symbol in attempted_symbols:
            if symbol in latest_symbol_attempt:
                continue
            latest_symbol_attempt[symbol] = {
                "processed": symbol in processed_in_attempt,
                "source_date": dates_in_attempt.get(symbol),
                "download_failed": symbol in download_errors_in_attempt,
            }

    processed_symbols = {
        symbol
        for symbol, attempt in latest_symbol_attempt.items()
        if attempt["processed"]
    }
    source_latest_dates = {
        symbol: attempt["source_date"]
        for symbol, attempt in latest_symbol_attempt.items()
        if isinstance(attempt["source_date"], str) and attempt["source_date"]
    }
    download_error_symbols = {
        symbol
        for symbol, attempt in latest_symbol_attempt.items()
        if attempt["download_failed"]
    }

    latest_market_session_date = max(
        (
            str(run.summary.get("source_latest_index_date"))
            for run in workflow_runs
            if isinstance(run.summary, dict)
            and run.summary.get("source_latest_index_date")
        ),
        default=None,
    )

    stock_rows = db.execute(
        sa.select(
            Stock.symbol,
            Stock.name,
            sa.func.max(Price.date).label("db_latest_date"),
        )
        .outerjoin(Price, Price.stock_id == Stock.id)
        .where(
            Stock.is_active.is_(True),
            Stock.instrument_type == "ordinary",
        )
        .group_by(Stock.id, Stock.symbol, Stock.name)
    ).all()
    stock_dates = {
        str(row.symbol).upper(): row.db_latest_date.isoformat()
        if row.db_latest_date
        else None
        for row in stock_rows
    }
    stock_names = {
        str(row.symbol).upper(): row.name
        for row in stock_rows
    }
    catalogue_only = sorted(catalogue_symbols - set(stock_dates))
    database_only = sorted(set(stock_dates) - catalogue_symbols)

    diagnostic_rows: list[dict[str, Any]] = []
    status_counts: dict[str, int] = {}
    for symbol in sorted(catalogue_symbols):
        db_date = stock_dates.get(symbol)
        source_date = source_latest_dates.get(symbol)
        if symbol in download_error_symbols:
            status = "download_failed"
        elif symbol not in processed_symbols:
            status = "not_attempted"
        elif source_date is None:
            status = "source_date_unavailable"
        elif db_date is None:
            status = "no_database_history"
        elif latest_market_session_date and source_date < latest_market_session_date:
            status = "source_has_no_row_for_latest_market_session"
        elif db_date < source_date:
            status = "database_behind_source"
        elif db_date > source_date:
            status = "database_ahead_of_source_snapshot"
        else:
            status = "current"
        status_counts[status] = status_counts.get(status, 0) + 1
        if status != "current":
            diagnostic_rows.append(
                {
                    "symbol": symbol,
                    "name": stock_names.get(symbol),
                    "database_latest_date": db_date,
                    "source_latest_date": source_date,
                    "status": status,
                }
            )

    latest_attempt_by_offset: dict[int, AutomationRun] = {}
    unscoped_attempts: list[AutomationRun] = []
    for run in workflow_runs:
        if run.batch_offset is None:
            unscoped_attempts.append(run)
            continue
        previous = latest_attempt_by_offset.get(run.batch_offset)
        if previous is None or (
            run.started_at,
            run.id,
        ) > (
            previous.started_at,
            previous.id,
        ):
            latest_attempt_by_offset[run.batch_offset] = run
    effective_batch_runs = [
        *latest_attempt_by_offset.values(),
        *unscoped_attempts,
    ]
    successful_batches = sum(
        1 for run in effective_batch_runs if run.status == "success"
    )
    failed_batches = sum(
        1 for run in effective_batch_runs if run.status == "failed"
    )
    all_batches_succeeded = (
        bool(effective_batch_runs)
        and successful_batches == len(effective_batch_runs)
    )
    blocking_statuses = {
        "download_failed",
        "not_attempted",
        "source_date_unavailable",
        "no_database_history",
        "database_behind_source",
    }
    has_blocking_reconciliation = any(
        status_counts.get(status, 0) > 0 for status in blocking_statuses
    )
    import_complete = (
        all_batches_succeeded
        and bool(catalogue_symbols)
        and catalogue_symbols.issubset(processed_symbols)
        and not download_error_symbols
        and not has_blocking_reconciliation
    )
    return {
        "available": bool(catalogue_symbols),
        "status": "complete" if import_complete else "incomplete",
        "workflow_run_id": latest_import.run_key,
        "latest_import_started_at": (
            latest_import.started_at.isoformat() if latest_import.started_at else None
        ),
        "batch_count": len(effective_batch_runs),
        "import_attempt_count": len(workflow_runs),
        "successful_batches": successful_batches,
        "failed_batches": failed_batches,
        "import_complete": import_complete,
        "catalogue_ordinary_shares": len(catalogue_symbols),
        "processed_symbols": len(processed_symbols),
        "full_history_backfill_count": len(full_history_backfill_symbols),
        "full_history_backfill_symbols": sorted(full_history_backfill_symbols),
        "download_error_count": len(download_error_symbols),
        "download_error_symbols": sorted(download_error_symbols),
        "database_active_ordinary_shares": len(stock_dates),
        "catalogue_only_count": len(catalogue_only),
        "catalogue_only_symbols": catalogue_only,
        "database_only_count": len(database_only),
        "database_only_symbols": database_only,
        "latest_market_session_date": latest_market_session_date,
        "status_counts": status_counts,
        "symbol_diagnostics": diagnostic_rows[:100],
        "interpretation": (
            "A source file older than the latest index session means the source archive "
            "has no row for that symbol/session; it does not prove suspension or an "
            "import failure. Database rows are not modified by this diagnostic."
        ),
    }


@router.get("/automation/overview")
def get_automation_overview(db: DbSession) -> dict[str, Any]:
    """Expose read-only data coverage, saved signals, forward tests and pipeline health."""
    as_of = datetime.now(ZoneInfo("Asia/Kathmandu")).date()

    active_ordinary_count = db.scalar(
        sa.select(sa.func.count(Stock.id)).where(
            Stock.is_active.is_(True),
            Stock.instrument_type == "ordinary",
        )
    ) or 0
    price_stats = db.execute(
        sa.select(
            sa.func.count(Price.id),
            sa.func.count(sa.distinct(Price.stock_id)),
            sa.func.min(Price.date),
            sa.func.max(Price.date),
        )
        .join(Stock, Stock.id == Price.stock_id)
        .where(
            Stock.is_active.is_(True),
            Stock.instrument_type == "ordinary",
        )
    ).one()
    price_rows = int(price_stats[0] or 0)
    covered_ordinary_count = int(price_stats[1] or 0)
    first_price_date = price_stats[2]
    latest_price_date = price_stats[3]

    latest_price_by_stock = (
        sa.select(
            Price.stock_id.label("stock_id"),
            sa.func.max(Price.date).label("latest_date"),
        )
        .join(Stock, Stock.id == Price.stock_id)
        .where(
            Stock.is_active.is_(True),
            Stock.instrument_type == "ordinary",
        )
        .group_by(Price.stock_id)
        .subquery()
    )
    latest_session_covered_count = (
        int(
            db.scalar(
                sa.select(sa.func.count())
                .select_from(latest_price_by_stock)
                .where(latest_price_by_stock.c.latest_date == latest_price_date)
            )
            or 0
        )
        if latest_price_date
        else 0
    )
    latest_session_gap_condition = (
        sa.or_(
            latest_price_by_stock.c.latest_date.is_(None),
            latest_price_by_stock.c.latest_date < latest_price_date,
        )
        if latest_price_date
        else latest_price_by_stock.c.latest_date.is_(None)
    )
    latest_session_gap_rows = db.execute(
        sa.select(
            Stock.symbol,
            Stock.name,
            Stock.sector,
            latest_price_by_stock.c.latest_date,
        )
        .outerjoin(latest_price_by_stock, latest_price_by_stock.c.stock_id == Stock.id)
        .where(
            Stock.is_active.is_(True),
            Stock.instrument_type == "ordinary",
            latest_session_gap_condition,
        )
        .order_by(
            latest_price_by_stock.c.latest_date.asc().nulls_first(),
            Stock.symbol.asc(),
        )
        .limit(50)
    ).all()

    index_stats = db.execute(
        sa.select(
            sa.func.count(),
            sa.func.min(NEPSEIndex.date),
            sa.func.max(NEPSEIndex.date),
        )
    ).one()

    signal_count_rows = db.execute(
        sa.select(Signal.signal_type, sa.func.count())
        .where(
            Signal.provider == "research_score",
            Signal.model_source == "sector-stock-score-v1",
        )
        .group_by(Signal.signal_type)
    ).all()
    signal_counts = {str(signal_type): int(count) for signal_type, count in signal_count_rows}

    trigger_rows = db.scalars(
        sa.select(Signal).where(
            Signal.provider == "research_score",
            Signal.model_source == "sector-stock-score-v1",
            Signal.signal_type.in_(("BUY_TRIGGER", "SELL_TRIGGER")),
        )
    ).all()
    forward_progress: dict[str, dict[str, dict[str, int]]] = {
        str(horizon): {
            "buy": {"complete": 0, "pending": 0, "review_required": 0},
            "sell": {"complete": 0, "pending": 0, "review_required": 0},
        }
        for horizon in FORWARD_HORIZONS
    }
    for signal in trigger_rows:
        try:
            details = json.loads(signal.rule_params or "{}")
        except (TypeError, ValueError):
            details = {}
        details = details if isinstance(details, dict) else {}
        performance = details.get("forward_performance")
        performance = performance if isinstance(performance, dict) else {}
        outcomes = performance.get("outcomes")
        outcomes = outcomes if isinstance(outcomes, dict) else {}
        direction = "buy" if signal.signal_type == "BUY_TRIGGER" else "sell"
        for horizon in FORWARD_HORIZONS:
            outcome = outcomes.get(str(horizon))
            status = outcome.get("status") if isinstance(outcome, dict) else None
            bucket = (
                "complete"
                if status == "complete"
                else "review_required"
                if status == "review_required"
                else "pending"
            )
            forward_progress[str(horizon)][direction][bucket] += 1

    run_status_rows = db.execute(
        sa.select(AutomationRun.status, sa.func.count())
        .group_by(AutomationRun.status)
    ).all()
    automation_status_counts = {
        str(status): int(count) for status, count in run_status_rows
    }
    latest_run = db.scalars(
        sa.select(AutomationRun)
        .order_by(AutomationRun.started_at.desc(), AutomationRun.id.desc())
        .limit(1)
    ).first()
    source_diagnostics = _source_catalogue_diagnostics(db)

    return {
        "as_of": as_of.isoformat(),
        "market_data": {
            "active_ordinary_shares": int(active_ordinary_count),
            "shares_with_price_history": covered_ordinary_count,
            "shares_without_price_history": max(
                int(active_ordinary_count) - covered_ordinary_count, 0
            ),
            "coverage_pct": round(
                covered_ordinary_count / active_ordinary_count * 100.0, 2
            )
            if active_ordinary_count
            else 0.0,
            "shares_with_latest_session": latest_session_covered_count,
            "shares_not_at_latest_session": max(
                int(active_ordinary_count) - latest_session_covered_count, 0
            ),
            "latest_session_coverage_pct": round(
                latest_session_covered_count / active_ordinary_count * 100.0, 2
            )
            if active_ordinary_count
            else 0.0,
            "latest_session_gaps_returned": len(latest_session_gap_rows),
            "latest_session_gaps": [
                {
                    "symbol": row.symbol,
                    "name": row.name,
                    "sector": row.sector,
                    "last_price_date": (
                        row.latest_date.isoformat() if row.latest_date else None
                    ),
                }
                for row in latest_session_gap_rows
            ],
            "price_rows": price_rows,
            "first_price_date": first_price_date.isoformat() if first_price_date else None,
            "latest_price_date": latest_price_date.isoformat() if latest_price_date else None,
            "latest_price_age_calendar_days": (
                (as_of - latest_price_date).days if latest_price_date else None
            ),
        },
        "nepse_index": {
            "rows": int(index_stats[0] or 0),
            "first_date": index_stats[1].isoformat() if index_stats[1] else None,
            "latest_date": index_stats[2].isoformat() if index_stats[2] else None,
            "latest_age_calendar_days": (
                (as_of - index_stats[2]).days if index_stats[2] else None
            ),
        },
        "signals": {
            "snapshot_count": sum(signal_counts.values()),
            "counts_by_type": signal_counts,
            "buy_trigger_count": signal_counts.get("BUY_TRIGGER", 0),
            "sell_trigger_count": signal_counts.get("SELL_TRIGGER", 0),
        },
        "forward_testing": {
            "trigger_count": len(trigger_rows),
            "horizons": forward_progress,
            "methodology": (
                "BUY uses next-session open entry; SELL models an existing holder's "
                "next-session open exit versus continued holding. Results are not "
                "short-sale returns and remain subject to the raw-price/corporate-action "
                "disclaimer shown in the signal performance endpoint."
            ),
        },
        "automation": {
            "run_count": sum(automation_status_counts.values()),
            "status_counts": automation_status_counts,
            "latest_run": (
                {
                    "job_type": latest_run.job_type,
                    "status": latest_run.status,
                    "started_at": (
                        latest_run.started_at.isoformat()
                        if latest_run.started_at
                        else None
                    ),
                    "completed_at": (
                        latest_run.completed_at.isoformat()
                        if latest_run.completed_at
                        else None
                    ),
                    "error_category": latest_run.error_category,
                    "eligible_stocks": (
                        latest_run.summary.get("eligible_stocks")
                        if isinstance(latest_run.summary, dict)
                        else None
                    ),
                    "stocks_analyzed": (
                        latest_run.summary.get("stocks_analyzed")
                        if isinstance(latest_run.summary, dict)
                        else None
                    ),
                    "scan_coverage_pct": (
                        latest_run.summary.get("scan_coverage_pct")
                        if isinstance(latest_run.summary, dict)
                        else None
                    ),
                    "snapshot_coverage_pct": (
                        latest_run.summary.get("snapshot_coverage_pct")
                        if isinstance(latest_run.summary, dict)
                        else None
                    ),
                    "analysis_failure_count": (
                        latest_run.summary.get("analysis_failure_count")
                        if isinstance(latest_run.summary, dict)
                        else None
                    ),
                    "catalogue_symbols_count": (
                        latest_run.summary.get("catalogue_symbols_count")
                        if isinstance(latest_run.summary, dict)
                        else None
                    ),
                    "symbols_succeeded": (
                        latest_run.summary.get("symbols_succeeded")
                        if isinstance(latest_run.summary, dict)
                        else None
                    ),
                    "full_history_backfill_count": (
                        len(latest_run.summary.get("full_history_backfill_symbols", []))
                        if isinstance(latest_run.summary, dict)
                        and isinstance(
                            latest_run.summary.get("full_history_backfill_symbols"), list
                        )
                        else None
                    ),
                }
                if latest_run
                else None
            ),
        },
        "source_diagnostics": source_diagnostics,
    }


@router.get("/automation/history")
def get_automation_history(
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Expose compact job status and aggregate counts; never expose automation credentials."""
    rows = db.scalars(
        sa.select(AutomationRun)
        .order_by(AutomationRun.started_at.desc(), AutomationRun.id.desc())
        .limit(limit)
    ).all()
    return {
        "count": len(rows),
        "runs": [
            {
                "id": row.id,
                "job_type": row.job_type,
                "status": row.status,
                "run_key": row.run_key,
                "batch_offset": row.batch_offset,
                "records_processed": row.records_processed,
                "records_inserted": row.records_inserted,
                "records_updated": row.records_updated,
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "completed_at": row.completed_at.isoformat() if row.completed_at else None,
                "summary": row.summary or {},
                "error_category": row.error_category,
            }
            for row in rows
        ],
    }
