from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import numpy as np
import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from app.api.routes import research as research_routes
from app.models.automation_run import AutomationRun
from app.models.data_source import IngestionLog
from app.models.price import Price
from app.models.signal import Signal
from app.models.stock import Stock
from app.models.user import User
from app.services.stock_sector_research import StockSectorResearchService
from sqlalchemy.orm import Session


def test_signal_automation_token_requires_server_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(research_routes.settings, "signal_automation_token", "")
    with pytest.raises(HTTPException) as exc_info:
        research_routes._require_signal_automation_token(token="anything")
    assert exc_info.value.status_code == 503


def test_signal_automation_token_rejects_wrong_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(research_routes.settings, "signal_automation_token", "test-secret")
    with pytest.raises(HTTPException) as exc_info:
        research_routes._require_signal_automation_token(token="wrong-secret")
    assert exc_info.value.status_code == 401


def test_signal_automation_token_accepts_matching_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(research_routes.settings, "signal_automation_token", "test-secret")
    research_routes._require_signal_automation_token(token="test-secret")


def test_scan_endpoint_omits_chart_history_by_default(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "stocks_analyzed": 1,
        "signals": [
            {
                "symbol": "TEST",
                "price_history_for_chart": [{"date": "2026-01-01", "close": 100}],
            }
        ],
    }
    def fake_scan(
        self: StockSectorResearchService,
        limit: int,
    ) -> dict[str, object]:
        del self, limit
        return deepcopy(payload)

    monkeypatch.setattr(StockSectorResearchService, "scan_stocks", fake_scan)

    compact = research_routes.scan_stock_signals(db=db_session, limit=10)
    assert "price_history_for_chart" not in compact["signals"][0]

    detailed = research_routes.scan_stock_signals(
        db=db_session,
        limit=10,
        include_charts=True,
    )
    assert detailed["signals"][0]["price_history_for_chart"]

def test_automation_history_exposes_persisted_pipeline_runs_without_secrets(
    db_session: Session,
) -> None:
    db_session.add(
        AutomationRun(
            job_type="signal_scan",
            status="success",
            run_key="workflow-123",
            records_processed=240,
            records_inserted=12,
            records_updated=3,
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
            summary={"stocks_analyzed": 240, "signal_counts": {"BUY_TRIGGER": 4}},
        )
    )
    db_session.commit()

    result = research_routes.get_automation_history(db=db_session, limit=10)
    assert result["count"] == 1
    run = result["runs"][0]
    assert run["job_type"] == "signal_scan"
    assert run["status"] == "success"
    assert run["summary"]["stocks_analyzed"] == 240
    assert "token" not in run


def test_automation_run_is_recorded_before_work_and_finalized(db_session: Session) -> None:
    run_id = research_routes._start_automation_run(
        db_session,
        job_type="signal_scan",
        run_key="workflow-running",
    )
    running = db_session.get(AutomationRun, run_id)
    assert running is not None
    assert running.status == "running"
    assert running.completed_at is None

    completed = research_routes._finish_automation_run(
        db_session,
        run_id,
        status="success",
        records_processed=240,
        summary={"stocks_analyzed": 240},
    )
    assert completed.status == "success"
    assert completed.completed_at is not None
    assert completed.records_processed == 240
    assert completed.summary == {"stocks_analyzed": 240}

def test_github_actions_oidc_accepts_only_the_configured_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSigningKey:
        key = "test-public-key"

    claims = {
        "repository": research_routes.GITHUB_ACTIONS_REPOSITORY,
        "repository_id": research_routes.GITHUB_ACTIONS_REPOSITORY_ID,
        "repository_owner_id": research_routes.GITHUB_ACTIONS_OWNER_ID,
        "workflow_ref": research_routes.GITHUB_ACTIONS_WORKFLOW_REF,
        "ref": "refs/heads/main",
        "event_name": "schedule",
    }

    monkeypatch.setattr(
        research_routes._github_actions_jwks,
        "get_signing_key_from_jwt",
        lambda token: FakeSigningKey(),
    )
    monkeypatch.setattr(research_routes.jwt, "decode", lambda *args, **kwargs: claims)
    monkeypatch.setattr(research_routes.settings, "signal_automation_token", "")

    research_routes._require_signal_automation_token(
        token=None,
        authorization="Bearer test-github-oidc-token",
    )


def test_github_actions_oidc_rejects_another_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSigningKey:
        key = "test-public-key"

    claims = {
        "repository": "attacker/other-repository",
        "repository_id": research_routes.GITHUB_ACTIONS_REPOSITORY_ID,
        "repository_owner_id": research_routes.GITHUB_ACTIONS_OWNER_ID,
        "workflow_ref": research_routes.GITHUB_ACTIONS_WORKFLOW_REF,
        "ref": "refs/heads/main",
        "event_name": "schedule",
    }

    monkeypatch.setattr(
        research_routes._github_actions_jwks,
        "get_signing_key_from_jwt",
        lambda token: FakeSigningKey(),
    )
    monkeypatch.setattr(research_routes.jwt, "decode", lambda *args, **kwargs: claims)
    assert not research_routes._verify_github_actions_oidc_token("test-github-oidc-token")


def test_automation_overview_reports_archive_coverage_and_forward_progress(
    db_session: Session,
) -> None:
    stock = Stock(
        symbol="TEST",
        name="Test ordinary share",
        sector="Commercial Banks",
        instrument_type="ordinary",
        is_active=True,
    )
    older_stock = Stock(
        symbol="OLD",
        name="Older ordinary share",
        sector="Commercial Banks",
        instrument_type="ordinary",
        is_active=True,
    )
    db_session.add_all([stock, older_stock])
    db_session.flush()
    db_session.add_all(
        [
            Price(
                stock_id=stock.id,
                date=date(2026, 11, 23),
                open=100,
                high=105,
                low=98,
                close=103,
                volume=1000,
            ),
            Price(
                stock_id=stock.id,
                date=date(2026, 11, 24),
                open=103,
                high=108,
                low=101,
                close=106,
                volume=1200,
            ),
            Price(
                stock_id=older_stock.id,
                date=date(2026, 11, 23),
                open=90,
                high=95,
                low=88,
                close=94,
                volume=700,
            ),
        ]
    )
    db_session.add(
        Signal(
            stock_id=stock.id,
            date=date(2026, 11, 24),
            signal_type="BUY_TRIGGER",
            value=85,
            confidence=0.8,
            provider="research_score",
            model_source="sector-stock-score-v1",
            rule_params=json.dumps(
                {
                    "forward_performance": {
                        "outcomes": {
                            "1": {"status": "complete", "gross_return_pct": 2.0},
                            "5": {"status": "pending"},
                            "10": {"status": "review_required"},
                        }
                    }
                }
            ),
        )
    )
    db_session.add(
        AutomationRun(
            job_type="signal_scan",
            status="success",
            run_key="workflow-overview-test",
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
            records_processed=1,
            summary={
                "eligible_stocks": 1,
                "stocks_analyzed": 1,
                "scan_coverage_pct": 100.0,
                "snapshot_coverage_pct": 100.0,
                "analysis_failure_count": 0,
            },
        )
    )
    db_session.commit()

    result = research_routes.get_automation_overview(db=db_session)

    assert result["market_data"]["active_ordinary_shares"] == 2
    assert result["market_data"]["shares_with_price_history"] == 2
    assert result["market_data"]["coverage_pct"] == 100.0
    assert result["market_data"]["shares_with_latest_session"] == 1
    assert result["market_data"]["shares_not_at_latest_session"] == 1
    assert result["market_data"]["latest_session_coverage_pct"] == 50.0
    assert result["market_data"]["latest_session_gaps_returned"] == 1
    assert result["market_data"]["latest_session_gaps"][0]["symbol"] == "OLD"
    assert result["market_data"]["latest_session_gaps"][0]["last_price_date"] == "2026-11-23"
    assert result["market_data"]["price_rows"] == 3
    assert result["market_data"]["latest_price_date"] == "2026-11-24"
    assert result["signals"]["snapshot_count"] == 1
    assert result["signals"]["buy_trigger_count"] == 1
    assert result["forward_testing"]["horizons"]["1"]["buy"]["complete"] == 1
    assert result["forward_testing"]["horizons"]["5"]["buy"]["pending"] == 1
    assert (
        result["forward_testing"]["horizons"]["10"]["buy"]["review_required"] == 1
    )
    assert result["automation"]["run_count"] == 1
    assert result["automation"]["status_counts"]["success"] == 1
    assert result["automation"]["latest_run"]["eligible_stocks"] == 1
    assert result["automation"]["latest_run"]["stocks_analyzed"] == 1
    assert result["automation"]["latest_run"]["scan_coverage_pct"] == 100.0
    assert result["automation"]["latest_run"]["snapshot_coverage_pct"] == 100.0
    assert result["automation"]["latest_run"]["analysis_failure_count"] == 0

def test_source_catalogue_diagnostics_reconciles_source_and_database(
    db_session: Session,
) -> None:
    current = Stock(
        symbol="AAA",
        name="Current Company",
        sector="Hydropower",
        instrument_type="ordinary",
        is_active=True,
    )
    source_stale = Stock(
        symbol="BBB",
        name="Source-Stale Company",
        sector="Finance",
        instrument_type="ordinary",
        is_active=True,
    )
    db_session.add_all([current, source_stale])
    db_session.flush()
    db_session.add_all(
        [
            Price(
                stock_id=current.id,
                date=date(2026, 11, 27),
                open=100,
                high=105,
                low=98,
                close=103,
                volume=1000,
            ),
            Price(
                stock_id=source_stale.id,
                date=date(2026, 11, 23),
                open=90,
                high=95,
                low=88,
                close=94,
                volume=700,
            ),
        ]
    )
    run = AutomationRun(
        job_type="market_data_import",
        status="success",
        run_key="source-audit-test",
        started_at=datetime(2026, 11, 28, tzinfo=UTC),
        completed_at=datetime(2026, 11, 28, tzinfo=UTC),
        summary={"source_latest_index_date": "2026-11-27"},
    )
    db_session.add(run)
    db_session.flush()
    db_session.add(
        IngestionLog(
            source="nepal-market-data",
            status="success",
            records_fetched=3,
            records_inserted=1,
            records_rejected=0,
            started_at=datetime(2026, 11, 28, tzinfo=UTC),
            completed_at=datetime(2026, 11, 28, tzinfo=UTC),
            errors=json.dumps(
                {
                    "audit_version": 2,
                    "automation_run_id": run.id,
                    "catalogue_count": 3,
                    "catalogue_symbols": ["AAA", "BBB", "MISS"],
                    "processed_symbols": ["AAA", "BBB", "MISS"],
                    "full_history_backfill_symbols": ["MISS"],
                    "source_latest_dates": {
                        "AAA": "2026-11-27",
                        "BBB": "2026-11-23",
                        "MISS": "2026-11-27",
                    },
                    "download_errors": [],
                }
            ),
        )
    )
    db_session.commit()

    result = research_routes._source_catalogue_diagnostics(db_session)

    assert result["available"] is True
    assert result["catalogue_ordinary_shares"] == 3
    assert result["database_active_ordinary_shares"] == 2
    assert result["catalogue_only_symbols"] == ["MISS"]
    assert result["full_history_backfill_count"] == 1
    assert result["full_history_backfill_symbols"] == ["MISS"]
    assert result["status_counts"]["current"] == 1
    assert result["status_counts"]["source_has_no_row_for_latest_market_session"] == 1
    assert result["status_counts"]["no_database_history"] == 1
    assert result["latest_market_session_date"] == "2026-11-27"
    assert result["import_complete"] is False

def test_automation_scan_marks_partial_universe_as_failed(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def partial_scan(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {
            "eligible_stocks": 3,
            "stocks_analyzed": 2,
            "scan_coverage_pct": 66.67,
            "analysis_failures": [
                {"symbol": "MISSING", "reason": "Insufficient valid OHLC history"}
            ],
            "snapshots_saved": 2,
            "signal_counts": {"HOLD": 2},
            "outcome_refresh": {},
            "model_version": "sector-stock-score-v1",
        }

    monkeypatch.setattr(
        research_routes,
        "refresh_and_save_stock_signals",
        partial_scan,
    )

    with pytest.raises(HTTPException) as exc_info:
        research_routes.automation_run_market_scan(
            db=db_session,
            _authorized=None,
            run_id="partial-universe-test",
        )

    assert exc_info.value.status_code == 502
    run = db_session.scalar(
        sa.select(AutomationRun).where(
            AutomationRun.job_type == "signal_scan",
            AutomationRun.run_key == "partial-universe-test",
        )
    )
    assert run is not None
    assert run.status == "failed"
    assert run.error_category == "PartialScan"
    assert run.records_processed == 2
    summary = run.summary
    assert summary is not None
    assert summary["eligible_stocks"] == 3
    assert summary["stocks_analyzed"] == 2
    assert summary["scan_coverage_pct"] == 66.67
    assert summary["snapshot_coverage_pct"] == 66.67
    assert summary["analysis_failure_count"] == 1
    assert summary["analysis_failures"][0]["symbol"] == "MISSING"


def test_automation_scan_marks_full_universe_as_success(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def complete_scan(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {
            "eligible_stocks": 2,
            "stocks_analyzed": 2,
            "scan_coverage_pct": 100.0,
            "analysis_failures": [],
            "snapshots_saved": 2,
            "signal_counts": {"HOLD": 2},
            "outcome_refresh": {},
            "model_version": "sector-stock-score-v1",
        }

    monkeypatch.setattr(
        research_routes,
        "refresh_and_save_stock_signals",
        complete_scan,
    )

    result = research_routes.automation_run_market_scan(
        db=db_session,
        _authorized=None,
        run_id="complete-universe-test",
    )

    assert result["scan_complete"] is True
    assert result["scan_coverage_pct"] == 100.0
    assert result["snapshot_coverage_pct"] == 100.0
    assert result["eligible_stocks"] == 2
    assert result["stocks_analyzed"] == 2
    run = db_session.scalar(
        sa.select(AutomationRun).where(
            AutomationRun.job_type == "signal_scan",
            AutomationRun.run_key == "complete-universe-test",
        )
    )
    assert run is not None
    assert run.status == "success"
    assert run.error_category is None




def test_github_actions_oidc_accepts_scoped_post_deploy_workflow_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSigningKey:
        key = "test-public-key"

    claims = {
        "repository": research_routes.GITHUB_ACTIONS_REPOSITORY,
        "repository_id": research_routes.GITHUB_ACTIONS_REPOSITORY_ID,
        "repository_owner_id": research_routes.GITHUB_ACTIONS_OWNER_ID,
        "workflow_ref": research_routes.GITHUB_ACTIONS_WORKFLOW_REF,
        "ref": "refs/heads/main",
        "event_name": "workflow_run",
    }
    monkeypatch.setattr(
        research_routes._github_actions_jwks,
        "get_signing_key_from_jwt",
        lambda token: FakeSigningKey(),
    )
    monkeypatch.setattr(research_routes.jwt, "decode", lambda *args, **kwargs: claims)
    monkeypatch.setattr(research_routes.settings, "signal_automation_token", "")

    research_routes._require_signal_automation_token(
        token=None,
        authorization="Bearer test-github-oidc-token",
    )


def test_github_actions_oidc_rejects_unapproved_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSigningKey:
        key = "test-public-key"

    claims = {
        "repository": research_routes.GITHUB_ACTIONS_REPOSITORY,
        "repository_id": research_routes.GITHUB_ACTIONS_REPOSITORY_ID,
        "repository_owner_id": research_routes.GITHUB_ACTIONS_OWNER_ID,
        "workflow_ref": research_routes.GITHUB_ACTIONS_WORKFLOW_REF,
        "ref": "refs/heads/main",
        "event_name": "pull_request",
    }
    monkeypatch.setattr(
        research_routes._github_actions_jwks,
        "get_signing_key_from_jwt",
        lambda token: FakeSigningKey(),
    )
    monkeypatch.setattr(research_routes.jwt, "decode", lambda *args, **kwargs: claims)

    assert not research_routes._verify_github_actions_oidc_token(
        "test-github-oidc-token"
    )


def test_github_actions_oidc_rejects_direct_push_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSigningKey:
        key = "test-public-key"

    claims = {
        "repository": research_routes.GITHUB_ACTIONS_REPOSITORY,
        "repository_id": research_routes.GITHUB_ACTIONS_REPOSITORY_ID,
        "repository_owner_id": research_routes.GITHUB_ACTIONS_OWNER_ID,
        "workflow_ref": research_routes.GITHUB_ACTIONS_WORKFLOW_REF,
        "ref": "refs/heads/main",
        "event_name": "push",
    }
    monkeypatch.setattr(
        research_routes._github_actions_jwks,
        "get_signing_key_from_jwt",
        lambda token: FakeSigningKey(),
    )
    monkeypatch.setattr(research_routes.jwt, "decode", lambda *args, **kwargs: claims)

    assert not research_routes._verify_github_actions_oidc_token(
        "test-github-oidc-token"
    )



def test_signal_refresh_normalizes_numpy_values_before_persisting_and_returning(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stock = Stock(
        symbol="JSONTEST",
        name="JSON Serialization Test",
        sector="Hydropower",
        instrument_type="ordinary",
        is_active=True,
    )
    db_session.add(stock)
    db_session.commit()

    def fake_scan(
        self: StockSectorResearchService,
        limit: int,
    ) -> dict[str, Any]:
        del self, limit
        return {
            "as_of": "2026-11-27",
            "market_context": {"confirmed": np.bool_(True)},
            "eligible_stocks": 1,
            "stocks_analyzed": 1,
            "analysis_failures": [],
            "signals": [
                {
                    "symbol": "JSONTEST",
                    "as_of": "2026-11-27",
                    "signal": "HOLD",
                    "buy_score": 55,
                    "sell_score": 30,
                    "score_margin": 25,
                    "indicators": {
                        "close": 100.0,
                        "above_sma50": np.bool_(True),
                        "sample_count": np.int64(55),
                    },
                    "confirmation_gates": {"trend": np.bool_(True)},
                }
            ],
        }

    monkeypatch.setattr(StockSectorResearchService, "scan_stocks", fake_scan)

    result = research_routes.refresh_and_save_stock_signals(
        user=cast(User, None),
        db=db_session,
        limit=300,
    )

    saved = db_session.scalar(
        sa.select(Signal).where(
            Signal.stock_id == stock.id,
            Signal.provider == "research_score",
            Signal.model_source == "sector-stock-score-v1",
        )
    )
    assert saved is not None
    details = json.loads(saved.rule_params or "{}")
    assert details["snapshot"]["indicators"]["above_sma50"] is True
    assert details["snapshot"]["indicators"]["sample_count"] == 55
    assert result["signals"][0]["confirmation_gates"]["trend"] is True
    assert result["market_context"]["confirmed"] is True
    json.dumps(result)


def test_import_batch_audit_persists_recovery_and_freshness_context(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeImporter:
        def __init__(self, session: Session) -> None:
            self.session = session

        def sync_equities(self, **kwargs: Any) -> dict[str, Any]:
            assert kwargs["offset"] == 0
            return {
                "catalogue_symbols_count": 2,
                "catalogue_symbols": ["AAA", "BBB"],
                "symbols": ["AAA", "BBB"],
                "symbols_requested": 2,
                "symbols_succeeded": 2,
                "source_latest_dates": {
                    "AAA": "2026-11-27",
                    "BBB": None,
                },
                "full_history_backfill_symbols": [],
                "rows_fetched": 10,
                "rows_inserted": 4,
                "rows_updated": 6,
                "rows_rejected": 1,
                "errors": [],
            }

        def sync_nepse_index(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            return {"source_latest_date": "2026-11-27", "inserted": 3}

        def close(self) -> None:
            return None

    monkeypatch.setattr(research_routes, "NepalMarketDataImporter", FakeImporter)

    result = research_routes.automation_import_market_data(
        db=db_session,
        _authorized=None,
        offset=0,
        batch_size=10,
        start_date="2026-11-13",
        end_date=None,
        run_id="import-recovery-test",
    )

    assert result["symbols"] == ["AAA", "BBB"]
    run = db_session.scalar(
        sa.select(AutomationRun).where(
            AutomationRun.job_type == "market_data_import",
            AutomationRun.run_key == "import-recovery-test",
            AutomationRun.batch_offset == 0,
        )
    )
    assert run is not None
    assert run.status == "success"
    assert run.summary is not None
    assert run.summary["catalogue_symbols"] == ["AAA", "BBB"]
    assert run.summary["symbols"] == ["AAA", "BBB"]
    assert run.summary["source_latest_dates"]["AAA"] == "2026-11-27"
    assert run.summary["download_error_symbols"] == []
    assert run.summary["source_date_unavailable_symbols"] == ["BBB"]
    assert run.summary["source_latest_index_date"] == "2026-11-27"


def test_source_diagnostics_use_successful_latest_retry(
    db_session: Session,
) -> None:
    stock = Stock(
        symbol="RETRY",
        name="Retry Recovery Company",
        sector="Hydropower",
        instrument_type="ordinary",
        is_active=True,
    )
    db_session.add(stock)
    db_session.flush()
    db_session.add(
        Price(
            stock_id=stock.id,
            date=date(2026, 11, 27),
            open=100,
            high=105,
            low=98,
            close=103,
            volume=1000,
        )
    )
    earlier = AutomationRun(
        job_type="market_data_import",
        status="failed",
        run_key="retry-audit-test",
        batch_offset=0,
        started_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC),
        completed_at=datetime(2026, 11, 28, 10, 1, tzinfo=UTC),
        summary={"source_latest_index_date": "2026-11-27"},
    )
    later = AutomationRun(
        job_type="market_data_import",
        status="success",
        run_key="retry-audit-test",
        batch_offset=0,
        started_at=datetime(2026, 11, 28, 10, 2, tzinfo=UTC),
        completed_at=datetime(2026, 11, 28, 10, 3, tzinfo=UTC),
        summary={"source_latest_index_date": "2026-11-27"},
    )
    db_session.add_all([earlier, later])
    db_session.flush()
    db_session.add_all(
        [
            IngestionLog(
                source="nepal-market-data",
                status="failed",
                records_fetched=0,
                records_inserted=0,
                records_rejected=0,
                started_at=datetime(2026, 11, 28, 10, 0, tzinfo=UTC),
                completed_at=datetime(2026, 11, 28, 10, 1, tzinfo=UTC),
                errors=json.dumps(
                    {
                        "audit_version": 3,
                        "automation_run_id": earlier.id,
                        "catalogue_symbols": ["RETRY"],
                        "processed_symbols": [],
                        "source_latest_dates": {},
                        "download_errors": [
                            {"symbol": "RETRY", "error": "download_failed"}
                        ],
                    }
                ),
            ),
            IngestionLog(
                source="nepal-market-data",
                status="success",
                records_fetched=5,
                records_inserted=1,
                records_rejected=0,
                started_at=datetime(2026, 11, 28, 10, 2, tzinfo=UTC),
                completed_at=datetime(2026, 11, 28, 10, 3, tzinfo=UTC),
                errors=json.dumps(
                    {
                        "audit_version": 3,
                        "automation_run_id": later.id,
                        "catalogue_symbols": ["RETRY"],
                        "processed_symbols": ["RETRY"],
                        "source_latest_dates": {"RETRY": "2026-11-27"},
                        "download_errors": [],
                    }
                ),
            ),
        ]
    )
    db_session.commit()

    result = research_routes._source_catalogue_diagnostics(db_session)

    assert result["import_complete"] is True
    assert result["batch_count"] == 1
    assert result["import_attempt_count"] == 2
    assert result["successful_batches"] == 1
    assert result["failed_batches"] == 0
    assert result["processed_symbols"] == 1
    assert result["download_error_count"] == 0
    assert result["status_counts"]["current"] == 1


def test_forward_outcomes_persist_nepal_fee_aware_buy_and_sell_metrics(
    db_session: Session,
) -> None:
    buy_stock = Stock(
        symbol="NETBUY",
        name="Net Buy Test",
        sector="Hydropower",
        instrument_type="ordinary",
        is_active=True,
    )
    sell_stock = Stock(
        symbol="NETSELL",
        name="Net Sell Test",
        sector="Hydropower",
        instrument_type="ordinary",
        is_active=True,
    )
    db_session.add_all([buy_stock, sell_stock])
    db_session.flush()

    buy_signal = Signal(
        stock_id=buy_stock.id,
        date=date(2026, 12, 1),
        signal_type="BUY_TRIGGER",
        value=100.0,
        provider="research_score",
        model_source="sector-stock-score-v1",
        rule_params=json.dumps({"snapshot": {"close": 100.0}}),
    )
    sell_signal = Signal(
        stock_id=sell_stock.id,
        date=date(2026, 12, 1),
        signal_type="SELL_TRIGGER",
        value=100.0,
        provider="research_score",
        model_source="sector-stock-score-v1",
        rule_params=json.dumps({"snapshot": {"close": 100.0}}),
    )
    db_session.add_all([buy_signal, sell_signal])

    future_bars: list[Price] = []
    for index in range(1, 21):
        session_date = date(2026, 12, 1) + timedelta(days=index)
        future_bars.extend(
            [
                Price(
                    stock_id=buy_stock.id,
                    date=session_date,
                    open=100,
                    high=106,
                    low=99,
                    close=105,
                    volume=10000,
                ),
                Price(
                    stock_id=sell_stock.id,
                    date=session_date,
                    open=100,
                    high=101,
                    low=89,
                    close=90,
                    volume=10000,
                ),
            ]
        )
    db_session.add_all(future_bars)
    db_session.flush()

    refreshed = research_routes._update_forward_outcomes(db_session)
    assert refreshed["signals_evaluated"] == 2
    assert refreshed["signals_reprocessed"] == 2
    assert refreshed["horizon_results_completed"] == 8

    buy_details = json.loads(buy_signal.rule_params or "{}")
    sell_details = json.loads(sell_signal.rule_params or "{}")
    buy_performance = buy_details["forward_performance"]
    sell_performance = sell_details["forward_performance"]
    assert buy_performance["outcome_model_version"] == "nepal_fee_aware_v1"
    assert sell_performance["execution_assumptions"]["reference_notional_npr"] == 100000.0

    buy_one = buy_performance["outcomes"]["1"]
    assert buy_one["status"] == "complete"
    assert buy_one["net_status"] == "complete"
    assert buy_one["gross_return_pct"] == 5.0
    assert buy_one["net_return_pct"] < buy_one["gross_return_pct"]
    assert buy_one["total_fees_npr"] > 0
    assert isinstance(buy_one["successful_net"], bool)

    sell_one = sell_performance["outcomes"]["1"]
    assert sell_one["status"] == "complete"
    assert sell_one["net_status"] == "complete"
    assert sell_one["holding_return_pct"] == -10.0
    assert sell_one["sell_now_advantage_npr"] > 0
    assert sell_one["successful_exit_net"] is True

    scorecard = research_routes.get_saved_stock_signal_performance(
        db=db_session,
        limit=100,
    )
    assert scorecard["forward_outcome_model_version"] == "nepal_fee_aware_v1"
    assert scorecard["horizons"]["1"]["buy"]["net_samples"] == 1
    assert scorecard["horizons"]["1"]["buy"]["average_net_return_pct"] is not None
    assert scorecard["horizons"]["1"]["sell"]["net_comparison_samples"] == 1
    assert scorecard["horizons"]["1"]["sell"]["average_sell_now_advantage_npr"] > 0

    repeated = research_routes._update_forward_outcomes(db_session)
    assert repeated["signals_evaluated"] == 2
    assert repeated["signals_reprocessed"] == 0


def test_latest_universe_trust_warmup_uses_each_active_ordinary_share_latest_bar(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_a = Stock(
        symbol="WARM_A",
        instrument_type="ordinary",
        is_active=True,
    )
    active_b = Stock(
        symbol="WARM_B",
        instrument_type="ordinary",
        is_active=True,
    )
    inactive = Stock(
        symbol="WARM_INACTIVE",
        instrument_type="ordinary",
        is_active=False,
    )
    preferred = Stock(
        symbol="WARM_PREF",
        instrument_type="preferred",
        is_active=True,
    )
    db_session.add_all([active_a, active_b, inactive, preferred])
    db_session.flush()
    db_session.add_all(
        [
            Price(
                stock_id=active_a.id,
                date=date(2026, 11, 27),
                open=100,
                high=105,
                low=98,
                close=103,
                volume=1000,
            ),
            Price(
                stock_id=active_a.id,
                date=date(2026, 11, 30),
                open=103,
                high=108,
                low=101,
                close=106,
                volume=1200,
            ),
            Price(
                stock_id=active_b.id,
                date=date(2026, 11, 27),
                open=90,
                high=95,
                low=88,
                close=94,
                volume=700,
            ),
            Price(
                stock_id=inactive.id,
                date=date(2026, 11, 30),
                open=80,
                high=85,
                low=78,
                close=84,
                volume=500,
            ),
            Price(
                stock_id=preferred.id,
                date=date(2026, 11, 30),
                open=70,
                high=75,
                low=68,
                close=74,
                volume=400,
            ),
        ]
    )
    db_session.commit()

    evaluated: list[tuple[str, str, bool]] = []

    class FakeQualityService:
        def __init__(self, session: Session) -> None:
            assert session is db_session

        def evaluate_symbol_date(
            self,
            symbol: str,
            date_str: str,
            *,
            session: Session,
            persist: bool,
        ) -> dict[str, Any]:
            assert session is db_session
            evaluated.append((symbol, date_str, persist))
            return {"trust_score": 0.9, "safe": True}

        def get_system_mode(self) -> dict[str, Any]:
            return {"mode": "NORMAL", "unsafe_ratio": 0.0}

    monkeypatch.setattr(research_routes, "DataQualityService", FakeQualityService)

    result = research_routes._warm_latest_universe_trust(db_session)

    assert sorted(evaluated) == [
        ("WARM_A", "2026-11-30", False),
        ("WARM_B", "2026-11-27", False),
    ]
    assert result["eligible_symbols"] == 2
    assert result["trust_records_evaluated"] == 2
    assert result["safe_symbols"] == 2
    assert result["unsafe_symbols"] == 0
    assert result["system_mode"] == "NORMAL"
    assert result["latest_price_date"] == "2026-11-30"


def test_automation_feature_preparation_records_bounded_successful_batch(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_session.add_all(
        [
            Stock(symbol="AAA", instrument_type="ordinary", is_active=True),
            Stock(symbol="BBB", instrument_type="ordinary", is_active=True),
            Stock(symbol="PREF", instrument_type="preferred", is_active=True),
            Stock(symbol="INACTIVE", instrument_type="ordinary", is_active=False),
        ]
    )
    db_session.commit()
    warmup_calls: list[Session] = []

    def fake_warmup(session: Session) -> dict[str, Any]:
        warmup_calls.append(session)
        return {
            "eligible_symbols": 2,
            "trust_records_evaluated": 2,
            "safe_symbols": 2,
            "unsafe_symbols": 0,
            "system_mode": "NORMAL",
        }

    class FakeFeatureService:
        def __init__(self, session: Session) -> None:
            assert session is db_session

        def compute_features_multi_stock(
            self,
            symbols: list[str],
            start_date: str | None = None,
            end_date: str | None = None,
        ) -> dict[str, Any]:
            assert symbols == ["AAA"]
            assert start_date == "2022-01-01"
            assert end_date is None
            return {
                "symbols_requested": 1,
                "symbols_succeeded": 1,
                "total_processed_dates": 80,
                "total_gated_dates": 2,
                "total_inserted_rows": 78,
                "trust_records_evaluated": 80,
                "system_mode_at_start": "NORMAL",
                "trust_only_symbols": 0,
                "feature_generation_skipped": False,
                "errors": [],
            }

    monkeypatch.setattr(research_routes, "_warm_latest_universe_trust", fake_warmup)
    monkeypatch.setattr(research_routes, "FeatureService", FakeFeatureService)

    result = research_routes.automation_prepare_features(
        db=db_session,
        _authorized=None,
        run_id="feature-prep-test",
        offset=0,
        batch_size=1,
        start_date="2022-01-01",
        warmup=True,
    )

    assert result["eligible_symbols"] == 2
    assert result["symbols"] == ["AAA"]
    assert result["symbols_requested"] == 1
    assert result["symbols_succeeded"] == 1
    assert result["batch_complete"] is False
    assert result["trust_warmup"]["system_mode"] == "NORMAL"
    assert result["feature_generation"]["total_inserted_rows"] == 78
    assert warmup_calls == [db_session]

    audit = db_session.scalar(
        sa.select(AutomationRun).where(
            AutomationRun.job_type == "feature_preparation",
            AutomationRun.run_key == "feature-prep-test",
        )
    )
    assert audit is not None
    assert audit.status == "success"
    assert audit.batch_offset == 0
    assert audit.records_processed == 160
    assert audit.records_inserted == 78
    assert audit.records_updated == 80


def test_automation_feature_preparation_rejects_partial_batches(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_session.add(
        Stock(symbol="PARTIAL", instrument_type="ordinary", is_active=True)
    )
    db_session.commit()

    class PartialFeatureService:
        def __init__(self, session: Session) -> None:
            assert session is db_session

        def compute_features_multi_stock(
            self,
            symbols: list[str],
            start_date: str | None = None,
            end_date: str | None = None,
        ) -> dict[str, Any]:
            return {
                "symbols_requested": len(symbols),
                "symbols_succeeded": 0,
                "total_processed_dates": 0,
                "total_gated_dates": 0,
                "total_inserted_rows": 0,
                "trust_records_evaluated": 0,
                "system_mode_at_start": "SAFE_MODE",
                "trust_only_symbols": 0,
                "feature_generation_skipped": True,
                "errors": [{"symbol": "PARTIAL", "error": "fixture failure"}],
            }

    monkeypatch.setattr(research_routes, "FeatureService", PartialFeatureService)

    with pytest.raises(HTTPException) as exc_info:
        research_routes.automation_prepare_features(
            db=db_session,
            _authorized=None,
            run_id="feature-prep-partial",
            offset=0,
            batch_size=10,
        )

    assert exc_info.value.status_code == 502
    audit = db_session.scalar(
        sa.select(AutomationRun).where(
            AutomationRun.job_type == "feature_preparation",
            AutomationRun.run_key == "feature-prep-partial",
        )
    )
    assert audit is not None
    assert audit.status == "failed"
    assert audit.error_category == "FeaturePreparationPartial"
    assert audit.summary is not None
    assert audit.summary["feature_generation"]["errors"][0]["symbol"] == "PARTIAL"


def test_automation_feature_preparation_only_allows_warmup_on_first_batch(
    db_session: Session,
) -> None:
    with pytest.raises(HTTPException) as exc_info:
        research_routes.automation_prepare_features(
            db=db_session,
            _authorized=None,
            run_id="invalid-feature-warmup",
            offset=10,
            batch_size=10,
            warmup=True,
        )
    assert exc_info.value.status_code == 400


def test_automation_feature_preparation_stops_when_trust_warmup_is_safe_mode(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_session.add(
        Stock(symbol="UNSAFE", instrument_type="ordinary", is_active=True)
    )
    db_session.commit()

    monkeypatch.setattr(
        research_routes,
        "_warm_latest_universe_trust",
        lambda session: {
            "eligible_symbols": 1,
            "trust_records_evaluated": 1,
            "safe_symbols": 0,
            "unsafe_symbols": 1,
            "system_mode": "SAFE_MODE",
        },
    )

    class SafeModeFeatureService:
        def __init__(self, session: Session) -> None:
            assert session is db_session

        def compute_features_multi_stock(
            self,
            symbols: list[str],
            start_date: str | None = None,
            end_date: str | None = None,
        ) -> dict[str, Any]:
            return {
                "symbols_requested": len(symbols),
                "symbols_succeeded": len(symbols),
                "total_processed_dates": 0,
                "total_gated_dates": 0,
                "total_inserted_rows": 0,
                "trust_records_evaluated": 0,
                "system_mode_at_start": "SAFE_MODE",
                "trust_only_symbols": len(symbols),
                "feature_generation_skipped": True,
                "errors": [],
            }

    monkeypatch.setattr(research_routes, "FeatureService", SafeModeFeatureService)

    with pytest.raises(HTTPException) as exc_info:
        research_routes.automation_prepare_features(
            db=db_session,
            _authorized=None,
            run_id="feature-prep-safe-mode",
            offset=0,
            batch_size=10,
            warmup=True,
        )

    assert exc_info.value.status_code == 409
    audit = db_session.scalar(
        sa.select(AutomationRun).where(
            AutomationRun.job_type == "feature_preparation",
            AutomationRun.run_key == "feature-prep-safe-mode",
        )
    )
    assert audit is not None
    assert audit.status == "failed"
    assert audit.error_category == "SafeModeWarmup"
    assert audit.summary is not None
    assert audit.summary["feature_generation"]["feature_generation_skipped"] is True
