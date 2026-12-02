"""Strategy and backtest API routes."""

from typing import Annotated

import sqlalchemy as sa
from app.core.security import get_current_user
from app.db.session import get_db
from app.models.backtest import Backtest
from app.models.strategy import Strategy
from app.models.user import User
from app.schemas.strategy import (
    BacktestCreate,
    BenchmarkCompareRequest,
    StrategyCreate,
    StrategyDetailResponse,
    StrategyEvaluationCreate,
    StrategyResponse,
)
from app.services.backtest import BacktestService
from app.services.backtest_ledger import BacktestLedgerService
from app.services.benchmark import BenchmarkService
from app.services.strategy import StrategyService
from app.services.strategy_evaluation import StrategyEvaluationService
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

router = APIRouter(prefix="/strategies", tags=["strategies"])
DbSession = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


@router.post("/", response_model=StrategyResponse)
def create_strategy(
    request: StrategyCreate,
    user: CurrentUser,
    db: DbSession,
) -> StrategyResponse:
    service = StrategyService(session=db)
    # Persist the executable strategy rules at the top level. BacktestEngine
    # reads symbols/entry_rules/exit_rules/risk_rules directly from Strategy.config;
    # storing the full request model here would nest those rules under "config".
    strategy_config = dict(request.config)
    if request.description:
        strategy_config.setdefault("description", request.description)

    strategy = service.create_strategy(
        name=request.name,
        version=request.version,
        config=strategy_config,
    )
    return StrategyResponse(
        id=strategy.id,
        name=strategy.name,
        version=strategy.version,
        created_at=strategy.created_at.isoformat() if strategy.created_at else None,
    )


@router.get("/", response_model=list[StrategyResponse])
def list_strategies(
    db: DbSession,
    limit: int = 100,
    offset: int = 0,
) -> list[StrategyResponse]:
    service = StrategyService(session=db)
    strategies = service.list_strategies(limit=limit, offset=offset)
    return [
        StrategyResponse(
            id=s.id,
            name=s.name,
            version=s.version,
            created_at=s.created_at.isoformat() if s.created_at else None,
        )
        for s in strategies
    ]


@router.get("/{strategy_id}", response_model=StrategyDetailResponse)
def get_strategy(
    strategy_id: int,
    db: DbSession,
) -> StrategyDetailResponse:
    service = StrategyService(session=db)
    strategy = service.get_strategy(strategy_id)
    if strategy is None:
        raise HTTPException(status_code=404, detail="Strategy not found")
    return StrategyDetailResponse(
        id=strategy.id,
        name=strategy.name,
        version=strategy.version,
        description=strategy.config.get("description"),
        config=strategy.config,
        created_at=strategy.created_at.isoformat() if strategy.created_at else None,
    )


@router.get("/backtests/readiness", response_model=dict)
def get_backtest_readiness(
    strategy_id: int,
    start_date: str,
    end_date: str,
    user: CurrentUser,
    db: DbSession,
) -> dict:
    """Inspect price, feature, benchmark and latest trust coverage without writing data."""
    from datetime import date

    from app.services.backtest_readiness import BacktestReadinessService

    try:
        date.fromisoformat(start_date)
        date.fromisoformat(end_date)
        return BacktestReadinessService(db).inspect(
            strategy_id=strategy_id,
            start_date=start_date,
            end_date=end_date,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/backtests", response_model=dict)
def run_backtest(
    request: BacktestCreate,
    user: CurrentUser,
    db: DbSession,
) -> dict:
    service = BacktestService(session=db)
    try:
        return service.run_backtest(
            strategy_id=request.strategy_id,
            config=request.config.model_dump(),
        )
    except ValueError as exc:
        detail = str(exc)
        status_code = (
            404
            if detail.startswith("Strategy ") and detail.endswith(" not found")
            else 422
        )
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/backtests/evaluate", response_model=dict)
def evaluate_strategy_holdout(
    request: StrategyEvaluationCreate,
    user: CurrentUser,
    db: DbSession,
) -> dict:
    service = StrategyEvaluationService(session=db)
    try:
        return service.run_holdout_evaluation(
            strategy_id=request.strategy_id,
            config=request.config.model_dump(),
            train_ratio=request.train_ratio,
        )
    except ValueError as exc:
        detail = str(exc)
        status_code = (
            404
            if detail.startswith("Strategy ") and detail.endswith(" not found")
            else 422
        )
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.get("/evaluations", response_model=list[dict])
def list_strategy_evaluations(
    db: DbSession,
    limit: int = 50,
) -> list[dict]:
    service = StrategyEvaluationService(session=db)
    return service.list_evaluations(limit=limit)


@router.get("/backtests/history")
def list_backtest_history(
    db: DbSession,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """List saved backtest runs newest first, without rerunning any simulation."""
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100")
    if offset < 0:
        raise HTTPException(status_code=422, detail="offset must be non-negative")

    rows = db.execute(
        sa.select(Backtest, Strategy.name, Strategy.version)
        .join(Strategy, Strategy.id == Backtest.strategy_id)
        .order_by(Backtest.created_at.desc(), Backtest.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    history: list[dict] = []
    for backtest, strategy_name, strategy_version in rows:
        saved = backtest.metrics if isinstance(backtest.metrics, dict) else {}
        nested = saved.get("metrics")
        metrics = nested if isinstance(nested, dict) else saved
        saved_trades = saved.get("trades")
        saved_trade_count = len(saved_trades) if isinstance(saved_trades, list) else 0
        effective_config = saved.get("config")
        run_config = effective_config if isinstance(effective_config, dict) else backtest.config
        history.append(
            {
                "id": backtest.id,
                "strategy_id": backtest.strategy_id,
                "strategy_name": strategy_name,
                "strategy_version": strategy_version,
                "created_at": (
                    backtest.created_at.isoformat() if backtest.created_at else None
                ),
                "start_date": run_config.get("start_date"),
                "end_date": run_config.get("end_date"),
                "initial_equity": metrics.get(
                    "initial_equity", backtest.config.get("initial_capital")
                ),
                "final_equity": metrics.get("final_equity"),
                "net_profit": metrics.get("net_profit"),
                "total_return": metrics.get("total_return"),
                "annualized_return": metrics.get("annualized_return"),
                "max_drawdown": metrics.get("max_drawdown"),
                "sharpe_ratio": metrics.get("sharpe_ratio"),
                "trade_fills": metrics.get("total_trades", saved_trade_count),
                "closed_round_trips": metrics.get("closed_round_trips"),
                "fee_model_version": run_config.get("fee_model_version"),
            }
        )
    return history


@router.get("/backtests/{backtest_id}/ledger")
def get_backtest_ledger(
    backtest_id: int,
    db: DbSession,
    limit: int = 500,
    offset: int = 0,
    snapshot_limit: int = 500,
) -> dict:
    """Return persisted fills, FIFO closed/open lots and daily P&L reconciliation."""
    if limit < 1 or limit > 1000:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 1000")
    if offset < 0:
        raise HTTPException(status_code=422, detail="offset must be non-negative")
    if snapshot_limit < 1 or snapshot_limit > 1000:
        raise HTTPException(
            status_code=422,
            detail="snapshot_limit must be between 1 and 1000",
        )

    ledger = BacktestLedgerService(session=db).get_ledger(
        backtest_id,
        limit=limit,
        offset=offset,
        snapshot_limit=snapshot_limit,
    )
    if ledger is None:
        raise HTTPException(status_code=404, detail="Backtest not found")
    return ledger


@router.get("/backtests/{backtest_id}")
def get_backtest(
    backtest_id: int,
    db: DbSession,
) -> dict:
    backtest = db.scalar(sa.select(Backtest).where(Backtest.id == backtest_id))
    if backtest is None:
        raise HTTPException(status_code=404, detail="Backtest not found")
    return {
        "id": backtest.id,
        "strategy_id": backtest.strategy_id,
        "config": backtest.config,
        "metrics": backtest.metrics,
        "created_at": backtest.created_at.isoformat() if backtest.created_at else None,
    }


@router.post("/benchmarks/compare", response_model=dict)
def compare_with_benchmark(
    request: BenchmarkCompareRequest,
    user: CurrentUser,
    db: DbSession,
) -> dict:
    service = BenchmarkService(session=db)
    if request.benchmark_type.value == "buy_and_hold":
        if not request.symbol:
            raise HTTPException(status_code=400, detail="Symbol required for buy_and_hold")
        result = service.run_buy_and_hold(
            symbol=request.symbol,
            start_date=request.start_date,
            end_date=request.end_date,
        )
    elif request.benchmark_type.value == "nepse_index":
        result = service.run_nepse_index(
            start_date=request.start_date,
            end_date=request.end_date,
        )
    else:
        raise HTTPException(status_code=400, detail="Unsupported benchmark type")

    return result
