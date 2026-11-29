"""Cross-stock chronological holdout validation for the canonical research score model.

This is an event-study ranking aid, not a capital-constrained portfolio simulation.
"""
from __future__ import annotations

from statistics import fmean, mean, median, stdev
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models.benchmark import NEPSEIndex
from app.models.stock import Stock
from app.services.nepal_transaction_costs import NepalEquityTransactionCostModel
from app.services.stock_sector_research import (
    SLIPPAGE_BPS,
    VALIDATION_REFERENCE_TRADE_NOTIONAL_NPR,
    StockSectorResearchService,
    _clean_after_latest_discontinuity,
    _historical_score_validation,
    _valid_history,
)


VALIDATION_HORIZONS = (5, 10, 20)


class UniverseScoreValidationService:
    """Evaluate active ordinary shares on a chronological out-of-sample holdout."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def run(
        self,
        *,
        sector: str | None = None,
        limit: int = 30,
        offset: int = 0,
        min_samples: int = 5,
    ) -> dict[str, Any]:
        """Rank a bounded stock cohort by historical score-model excess returns.

        The 70/30 chronological split and the underlying entry/exit assumptions
        are shared with the single-stock validation shown on the stock-detail page.
        All same-sector member histories are retained so sector-relative strength
        is calculated from date-matched observations rather than future data.
        """
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if not 0 <= offset <= 500:
            raise ValueError("offset must be between 0 and 500")
        if not 1 <= min_samples <= 50:
            raise ValueError("min_samples must be between 1 and 50")

        query = (
            sa.select(Stock)
            .where(
                Stock.instrument_type == "ordinary",
                Stock.is_active.is_(True),
            )
            .order_by(Stock.symbol)
        )
        normalized_sector = sector.strip() if sector and sector.strip() else None
        if normalized_sector:
            query = query.where(Stock.sector == normalized_sector)

        cohort = list(self.session.scalars(query).all())
        selected = cohort[offset : offset + limit]
        if not selected:
            return {
                "model_version": "sector-stock-score-v1",
                "sector_filter": normalized_sector,
                "requested_limit": limit,
                "requested_offset": offset,
                "eligible_symbols_in_cohort": len(cohort),
                "symbols_analyzed": 0,
                "rank_eligible_symbols": 0,
                "minimum_buy_samples_for_ranking": min_samples,
                "results": [],
                "cross_symbol_summary": {},
                "methodology": self._methodology(),
            }

        research = StockSectorResearchService(self.session)
        histories = research._load_histories(cohort, 800)
        benchmark_rows = self.session.scalars(
            sa.select(NEPSEIndex)
            .order_by(NEPSEIndex.date.desc())
            .limit(800)
        ).all()
        benchmark_rows = list(reversed(benchmark_rows))

        members_by_sector: dict[str, list[tuple[int, list[Any]]]] = {}
        for member in cohort:
            if member.sector:
                members_by_sector.setdefault(member.sector, []).append(
                    (member.id, histories.get(member.id, []))
                )

        results: list[dict[str, Any]] = []
        for stock in selected:
            raw_history = histories.get(stock.id, [])
            clean_history, discontinuity = _clean_after_latest_discontinuity(raw_history)
            if stock.sector:
                sector_histories = [
                    member_history
                    for member_id, member_history in members_by_sector.get(stock.sector, [])
                    if member_id != stock.id
                ]
            else:
                sector_histories = []

            validation = _historical_score_validation(
                clean_history,
                benchmark_rows,
                sector_histories,
            )
            validation_results = validation.get("results", {})
            horizon_metrics: dict[str, dict[str, Any]] = {}
            for horizon in VALIDATION_HORIZONS:
                metrics = validation_results.get(f"forward_{horizon}d", {})
                buy_samples = int(metrics.get("buy_sample_count", 0) or 0)
                benchmark_samples = int(
                    metrics.get("nepse_benchmark_sample_count", 0) or 0
                )
                buy_mean = metrics.get("buy_mean_net_return")
                buy_win_rate = metrics.get("buy_win_rate")
                nepse_mean = metrics.get("nepse_mean_return")
                excess = metrics.get("mean_excess_vs_nepse")
                sell_samples = int(metrics.get("sell_sample_count", 0) or 0)
                sell_negative_share = metrics.get("negative_return_share_after_sell")
                horizon_metrics[str(horizon)] = {
                    "buy_samples": buy_samples,
                    "nepse_benchmark_samples": benchmark_samples,
                    "buy_win_rate_pct": self._percent(buy_win_rate),
                    "buy_mean_gross_return_pct": self._percent(
                        metrics.get("buy_mean_gross_return")
                    ),
                    "buy_mean_net_return_pct": self._percent(buy_mean),
                    "buy_median_net_return_pct": self._percent(
                        metrics.get("buy_median_net_return")
                    ),
                    "buy_mean_entry_fee_npr": metrics.get("buy_mean_entry_fee_npr"),
                    "buy_mean_exit_fee_npr": metrics.get("buy_mean_exit_fee_npr"),
                    "buy_mean_total_fee_npr": metrics.get("buy_mean_total_fee_npr"),
                    "buy_mean_fee_drag_pct": metrics.get("buy_mean_fee_drag_pct"),
                    "nepse_mean_return_pct": self._percent(nepse_mean),
                    "mean_excess_vs_nepse_pct": self._percent(excess),
                    "sell_samples": sell_samples,
                    "negative_return_share_after_sell_pct": self._percent(
                        sell_negative_share
                    ),
                    "mean_forward_return_after_sell_pct": self._percent(
                        metrics.get("mean_forward_return_after_sell")
                    ),
                }

            twenty = horizon_metrics["20"]
            rank_eligible = (
                validation.get("status") == "evaluated"
                and twenty["buy_samples"] >= min_samples
                and twenty["nepse_benchmark_samples"] >= min_samples
                and twenty["mean_excess_vs_nepse_pct"] is not None
            )
            results.append(
                {
                    "symbol": stock.symbol,
                    "name": stock.name,
                    "sector": stock.sector,
                    "validation_status": validation.get("status", "unavailable"),
                    "test_start_date": validation.get("test_start_date"),
                    "test_end_date": validation.get("test_end_date"),
                    "clean_history_bars": len(clean_history),
                    "price_discontinuity_flagged": bool(discontinuity.get("flagged")),
                    "buy_trigger_count": int(validation.get("buy_trigger_count", 0) or 0),
                    "sell_trigger_count": int(validation.get("sell_trigger_count", 0) or 0),
                    "unsupported_fee_schedule_events": int(
                        validation.get("assumptions", {}).get(
                            "unsupported_fee_schedule_events", 0
                        ) or 0
                    ),
                    "reference_size_rejections": int(
                        validation.get("assumptions", {}).get(
                            "reference_size_rejections", 0
                        ) or 0
                    ),
                    "rank_eligible": rank_eligible,
                    "rank_basis": "20-session mean net BUY excess return versus NEPSE",
                    "horizons": horizon_metrics,
                    "validation_reason": validation.get("reason"),
                }
            )

        results.sort(
            key=lambda item: (
                not item["rank_eligible"],
                -(
                    item["horizons"]["20"]["mean_excess_vs_nepse_pct"]
                    if item["horizons"]["20"]["mean_excess_vs_nepse_pct"] is not None
                    else -1_000_000.0
                ),
                -item["horizons"]["20"]["buy_samples"],
                item["symbol"],
            )
        )
        rank = 0
        for item in results:
            if item["rank_eligible"]:
                rank += 1
                item["rank"] = rank
            else:
                item["rank"] = None

        ranked = [item for item in results if item["rank_eligible"]]
        cross_symbol_summary: dict[str, dict[str, Any]] = {}
        for horizon in VALIDATION_HORIZONS:
            eligible_metrics = [
                item["horizons"][str(horizon)]
                for item in ranked
                if (
                    item["horizons"][str(horizon)]["buy_samples"] >= min_samples
                    and item["horizons"][str(horizon)]["nepse_benchmark_samples"]
                    >= min_samples
                )
            ]
            cross_symbol_summary[str(horizon)] = {
                "symbols_with_minimum_samples": len(eligible_metrics),
                "mean_symbol_buy_win_rate_pct": self._mean_field(
                    eligible_metrics, "buy_win_rate_pct"
                ),
                "mean_symbol_buy_net_return_pct": self._mean_field(
                    eligible_metrics, "buy_mean_net_return_pct"
                ),
                "mean_symbol_excess_vs_nepse_pct": self._mean_field(
                    eligible_metrics, "mean_excess_vs_nepse_pct"
                ),
            }

        latest_price_date = max(
            (rows[-1].date.isoformat() for rows in histories.values() if rows),
            default=None,
        )
        return {
            "model_version": "sector-stock-score-v1",
            "sector_filter": normalized_sector,
            "requested_limit": limit,
            "requested_offset": offset,
            "eligible_symbols_in_cohort": len(cohort),
            "symbols_analyzed": len(results),
            "rank_eligible_symbols": len(ranked),
            "minimum_buy_samples_for_ranking": min_samples,
            "latest_price_date_in_cohort": latest_price_date,
            "ranking_method": (
                "Descending 20-session mean net BUY return in the chronological "
                "out-of-sample period minus matched NEPSE Index return. "
                "Only symbols meeting both the minimum stock BUY-sample and matched-NEPSE "
                "sample thresholds are ranked."
            ),
            "results": results,
            "cross_symbol_summary": cross_symbol_summary,
            "methodology": self._methodology(),
        }

    def walk_forward(
        self,
        *,
        sector: str | None = None,
        limit: int = 20,
        offset: int = 0,
        min_samples: int = 5,
        folds: int = 3,
        initial_train_fraction: float = 0.50,
    ) -> dict[str, Any]:
        """Run sequential, non-overlapping OOS folds with expanding history.

        The sector-stock-score-v1 rules and weights remain frozen. Each fold
        uses only observations available by that date; this is walk-forward
        evaluation of a fixed rule model, not model fitting or weight tuning.
        """
        if not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50 for walk-forward runs")
        if not 0 <= offset <= 500:
            raise ValueError("offset must be between 0 and 500")
        if not 1 <= min_samples <= 50:
            raise ValueError("min_samples must be between 1 and 50")
        if not 3 <= folds <= 5:
            raise ValueError("folds must be between 3 and 5")
        if not 0.40 <= initial_train_fraction <= 0.70:
            raise ValueError("initial_train_fraction must be between 0.40 and 0.70")

        normalized_sector = sector.strip() if sector and sector.strip() else None
        query = (
            sa.select(Stock)
            .where(
                Stock.instrument_type == "ordinary",
                Stock.is_active.is_(True),
            )
            .order_by(Stock.symbol)
        )
        if normalized_sector:
            query = query.where(Stock.sector == normalized_sector)
        cohort = list(self.session.scalars(query).all())
        selected = cohort[offset : offset + limit]
        research = StockSectorResearchService(self.session)
        histories = research._load_histories(cohort, 800)
        benchmark_rows = list(
            reversed(
                self.session.scalars(
                    sa.select(NEPSEIndex)
                    .order_by(NEPSEIndex.date.desc())
                    .limit(800)
                ).all()
            )
        )

        members_by_sector: dict[str, list[tuple[int, list[Any]]]] = {}
        for member in cohort:
            if member.sector:
                members_by_sector.setdefault(member.sector, []).append(
                    (member.id, _valid_history(histories.get(member.id, [])))
                )

        results: list[dict[str, Any]] = []
        for stock in selected:
            rows = _valid_history(histories.get(stock.id, []))
            sector_histories = (
                [
                    member_history
                    for member_id, member_history in members_by_sector.get(stock.sector, [])
                    if member_id != stock.id
                ]
                if stock.sector
                else []
            )
            initial_end = max(200, int(len(rows) * initial_train_fraction))
            signal_test_end = len(rows) - max(VALIDATION_HORIZONS) - 1
            test_sessions = signal_test_end - initial_end
            minimum_fold_sessions = 30

            if len(rows) < 250 or test_sessions < folds * minimum_fold_sessions:
                results.append(
                    {
                        "symbol": stock.symbol,
                        "name": stock.name,
                        "sector": stock.sector,
                        "validation_status": "insufficient_history",
                        "clean_history_bars": len(rows),
                        "initial_history_sessions": min(initial_end, len(rows)),
                        "requested_folds": folds,
                        "completed_folds": 0,
                        "rank_eligible": False,
                        "rank": None,
                        "horizons": {},
                        "folds": [],
                        "validation_reason": (
                            f"At least {folds * minimum_fold_sessions} evaluable signal "
                            "sessions after the initial history and 20-session outcome buffer "
                            "are required."
                        ),
                    }
                )
                continue

            all_samples: dict[str, dict[str, list[float]]] = {
                str(horizon): {
                    "buy_net": [],
                    "buy_gross": [],
                    "buy_entry_fee_npr": [],
                    "buy_exit_fee_npr": [],
                    "buy_total_fee_npr": [],
                    "buy_fee_drag_pct": [],
                    "benchmark": [],
                    "excess": [],
                    "sell_following": [],
                }
                for horizon in VALIDATION_HORIZONS
            }
            fold_rows: list[dict[str, Any]] = []
            last_buy_index: int | None = None
            last_sell_index: int | None = None
            positive_excess_folds = 0
            folds_with_20d_samples = 0
            buy_triggers = 0
            sell_triggers = 0
            unsupported_fee_schedule_events = 0
            reference_size_rejections = 0

            for fold_index in range(folds):
                fold_start = initial_end + (test_sessions * fold_index) // folds
                fold_end = initial_end + (test_sessions * (fold_index + 1)) // folds
                buffered_end = min(
                    len(rows),
                    fold_end + max(VALIDATION_HORIZONS) + 1,
                )
                fold_input = rows[:buffered_end]
                benchmark_cutoff = fold_input[-1].date
                point_in_time_benchmark = [
                    item for item in benchmark_rows if item.date <= benchmark_cutoff
                ]
                validation = _historical_score_validation(
                    fold_input,
                    point_in_time_benchmark,
                    sector_histories,
                    evaluation_start_index=fold_start,
                    cooldown_buy_index=last_buy_index,
                    cooldown_sell_index=last_sell_index,
                    point_in_time_discontinuity=True,
                    include_raw_returns=True,
                )
                validation_assumptions = validation.get("assumptions", {})
                validation_assumptions = (
                    validation_assumptions
                    if isinstance(validation_assumptions, dict)
                    else {}
                )
                unsupported_fee_schedule_events += int(
                    validation_assumptions.get("unsupported_fee_schedule_events", 0) or 0
                )
                reference_size_rejections += int(
                    validation_assumptions.get("reference_size_rejections", 0) or 0
                )
                sample_payload = validation.get("sample_returns", {})
                sample_payload = sample_payload if isinstance(sample_payload, dict) else {}
                fold_horizons: dict[str, dict[str, Any]] = {}
                for horizon in VALIDATION_HORIZONS:
                    key = str(horizon)
                    by_type: dict[str, list[float]] = {}
                    for sample_type in (
                        "buy_net",
                        "buy_gross",
                        "buy_entry_fee_npr",
                        "buy_exit_fee_npr",
                        "buy_total_fee_npr",
                        "buy_fee_drag_pct",
                        "benchmark",
                        "excess",
                        "sell_following",
                    ):
                        bucket = sample_payload.get(sample_type, {})
                        values = bucket.get(key, []) if isinstance(bucket, dict) else []
                        by_type[sample_type] = [
                            float(value) for value in values
                            if isinstance(value, int | float)
                        ]
                        all_samples[key][sample_type].extend(by_type[sample_type])
                    buy_stats = self._summarize_returns(by_type["buy_net"])
                    benchmark_stats = self._summarize_returns(by_type["benchmark"])
                    excess_stats = self._summarize_returns(by_type["excess"])
                    sell_stats = self._summarize_returns(by_type["sell_following"])
                    gross_stats = self._summarize_returns(by_type["buy_gross"])
                    fold_horizons[key] = {
                        "buy_samples": buy_stats["samples"],
                        "buy_win_rate_pct": buy_stats["win_rate_pct"],
                        "buy_mean_net_return_pct": buy_stats["mean_return_pct"],
                        "buy_median_net_return_pct": buy_stats["median_return_pct"],
                        "buy_mean_gross_return_pct": gross_stats["mean_return_pct"],
                        "buy_mean_entry_fee_npr": (
                            round(mean(by_type["buy_entry_fee_npr"]), 2)
                            if by_type["buy_entry_fee_npr"] else None
                        ),
                        "buy_mean_exit_fee_npr": (
                            round(mean(by_type["buy_exit_fee_npr"]), 2)
                            if by_type["buy_exit_fee_npr"] else None
                        ),
                        "buy_mean_total_fee_npr": (
                            round(mean(by_type["buy_total_fee_npr"]), 2)
                            if by_type["buy_total_fee_npr"] else None
                        ),
                        "buy_mean_fee_drag_pct": (
                            round(mean(by_type["buy_fee_drag_pct"]), 4)
                            if by_type["buy_fee_drag_pct"] else None
                        ),
                        "nepse_benchmark_samples": benchmark_stats["samples"],
                        "nepse_mean_return_pct": benchmark_stats["mean_return_pct"],
                        "mean_excess_vs_nepse_pct": excess_stats["mean_return_pct"],
                        "sell_samples": sell_stats["samples"],
                        "negative_return_share_after_sell_pct": sell_stats["negative_return_share_pct"],
                        "mean_forward_return_after_sell_pct": sell_stats["mean_return_pct"],
                    }

                buy_indices = validation.get("buy_trigger_indices", [])
                sell_indices = validation.get("sell_trigger_indices", [])
                if buy_indices:
                    last_buy_index = max(int(value) for value in buy_indices)
                if sell_indices:
                    last_sell_index = max(int(value) for value in sell_indices)
                buy_triggers += int(validation.get("buy_trigger_count", 0) or 0)
                sell_triggers += int(validation.get("sell_trigger_count", 0) or 0)

                twenty = fold_horizons["20"]
                has_20d_sample = (
                    twenty["buy_samples"] > 0
                    and twenty["nepse_benchmark_samples"] > 0
                    and twenty["mean_excess_vs_nepse_pct"] is not None
                )
                if has_20d_sample:
                    folds_with_20d_samples += 1
                    if twenty["mean_excess_vs_nepse_pct"] > 0:
                        positive_excess_folds += 1
                fold_rows.append(
                    {
                        "fold": fold_index + 1,
                        "status": validation.get("status", "unavailable"),
                        "initial_history_end": rows[fold_start - 1].date.isoformat(),
                        "test_start_date": rows[fold_start].date.isoformat(),
                        "test_end_date": rows[fold_end - 1].date.isoformat(),
                        "test_signal_sessions": fold_end - fold_start,
                        "history_available_through": fold_input[-1].date.isoformat(),
                        "buy_triggers": int(validation.get("buy_trigger_count", 0) or 0),
                        "sell_triggers": int(validation.get("sell_trigger_count", 0) or 0),
                        "unsupported_fee_schedule_events": int(
                            validation_assumptions.get("unsupported_fee_schedule_events", 0) or 0
                        ),
                        "reference_size_rejections": int(
                            validation_assumptions.get("reference_size_rejections", 0) or 0
                        ),
                        "horizons": fold_horizons,
                        "warning": validation.get("warning"),
                    }
                )

            aggregate_horizons: dict[str, dict[str, Any]] = {}
            for horizon in VALIDATION_HORIZONS:
                key = str(horizon)
                samples = all_samples[key]
                buy_stats = self._summarize_returns(samples["buy_net"])
                benchmark_stats = self._summarize_returns(samples["benchmark"])
                excess_stats = self._summarize_returns(samples["excess"])
                sell_stats = self._summarize_returns(samples["sell_following"])
                gross_stats = self._summarize_returns(samples["buy_gross"])
                aggregate_horizons[key] = {
                    "buy_samples": buy_stats["samples"],
                    "buy_win_rate_pct": buy_stats["win_rate_pct"],
                    "buy_mean_net_return_pct": buy_stats["mean_return_pct"],
                    "buy_median_net_return_pct": buy_stats["median_return_pct"],
                    "buy_mean_gross_return_pct": gross_stats["mean_return_pct"],
                    "buy_mean_entry_fee_npr": (
                        round(mean(samples["buy_entry_fee_npr"]), 2)
                        if samples["buy_entry_fee_npr"] else None
                    ),
                    "buy_mean_exit_fee_npr": (
                        round(mean(samples["buy_exit_fee_npr"]), 2)
                        if samples["buy_exit_fee_npr"] else None
                    ),
                    "buy_mean_total_fee_npr": (
                        round(mean(samples["buy_total_fee_npr"]), 2)
                        if samples["buy_total_fee_npr"] else None
                    ),
                    "buy_mean_fee_drag_pct": (
                        round(mean(samples["buy_fee_drag_pct"]), 4)
                        if samples["buy_fee_drag_pct"] else None
                    ),
                    "buy_std_dev_net_return_pct": buy_stats["std_dev_pct"],
                    "buy_profit_factor": buy_stats["profit_factor"],
                    "nepse_benchmark_samples": benchmark_stats["samples"],
                    "nepse_mean_return_pct": benchmark_stats["mean_return_pct"],
                    "mean_excess_vs_nepse_pct": excess_stats["mean_return_pct"],
                    "sell_samples": sell_stats["samples"],
                    "negative_return_share_after_sell_pct": sell_stats["negative_return_share_pct"],
                    "mean_forward_return_after_sell_pct": sell_stats["mean_return_pct"],
                }

            completed_folds = sum(
                1 for item in fold_rows if item["status"] == "evaluated"
            )
            all_folds_evaluated = (
                len(fold_rows) == folds and completed_folds == folds
            )
            twenty = aggregate_horizons["20"]
            rank_eligible = (
                all_folds_evaluated
                and twenty["buy_samples"] >= min_samples
                and twenty["nepse_benchmark_samples"] >= min_samples
                and folds_with_20d_samples >= 2
                and twenty["mean_excess_vs_nepse_pct"] is not None
            )
            evidence = (
                "positive_in_majority_of_sampled_folds"
                if folds_with_20d_samples > 0
                and positive_excess_folds > folds_with_20d_samples / 2
                else "negative_in_majority_of_sampled_folds"
                if folds_with_20d_samples > 0
                and positive_excess_folds < folds_with_20d_samples / 2
                else "mixed_or_no_directional_edge"
            )
            results.append(
                {
                    "symbol": stock.symbol,
                    "name": stock.name,
                    "sector": stock.sector,
                    "validation_status": "evaluated" if all_folds_evaluated else "partial",
                    "clean_history_bars": len(rows),
                    "initial_history_sessions": initial_end,
                    "requested_folds": folds,
                    "completed_folds": completed_folds,
                    "buy_trigger_count": buy_triggers,
                    "sell_trigger_count": sell_triggers,
                    "unsupported_fee_schedule_events": unsupported_fee_schedule_events,
                    "reference_size_rejections": reference_size_rejections,
                    "folds_with_20d_samples": folds_with_20d_samples,
                    "positive_excess_folds_20d": positive_excess_folds,
                    "walk_forward_evidence": evidence,
                    "rank_eligible": rank_eligible,
                    "rank": None,
                    "rank_basis": (
                        "20-session mean net BUY excess return versus matched NEPSE "
                        "across all out-of-sample fold events"
                    ),
                    "horizons": aggregate_horizons,
                    "folds": fold_rows,
                    "validation_reason": None if rank_eligible else (
                        "Ranking requires the configured total sample count and 20-session "
                        "matched benchmark samples in at least two distinct test folds."
                    ),
                }
            )

        results.sort(
            key=lambda item: (
                not item["rank_eligible"],
                -(
                    item.get("horizons", {}).get("20", {}).get("mean_excess_vs_nepse_pct")
                    if item.get("horizons", {}).get("20", {}).get("mean_excess_vs_nepse_pct") is not None
                    else -1_000_000.0
                ),
                -item.get("horizons", {}).get("20", {}).get("buy_samples", 0),
                item["symbol"],
            )
        )
        rank = 0
        for item in results:
            if item["rank_eligible"]:
                rank += 1
                item["rank"] = rank

        ranked = [item for item in results if item["rank_eligible"]]
        cross_symbol_summary = {}
        for horizon in VALIDATION_HORIZONS:
            key = str(horizon)
            eligible = [
                item["horizons"][key]
                for item in ranked
                if item["horizons"][key]["buy_samples"] >= min_samples
            ]
            cross_symbol_summary[key] = {
                "symbols_with_minimum_samples": len(eligible),
                "mean_symbol_buy_win_rate_pct": self._mean_field(eligible, "buy_win_rate_pct"),
                "mean_symbol_buy_net_return_pct": self._mean_field(
                    eligible, "buy_mean_net_return_pct"
                ),
                "mean_symbol_excess_vs_nepse_pct": self._mean_field(
                    eligible, "mean_excess_vs_nepse_pct"
                ),
            }

        latest_price_date = max(
            (values[-1].date.isoformat() for values in histories.values() if values),
            default=None,
        )
        return {
            "model_version": "sector-stock-score-v1",
            "validation_method": "expanding_walk_forward_fixed_rule",
            "sector_filter": normalized_sector,
            "requested_limit": limit,
            "requested_offset": offset,
            "eligible_symbols_in_cohort": len(cohort),
            "symbols_analyzed": len(results),
            "rank_eligible_symbols": len(ranked),
            "minimum_buy_samples_for_ranking": min_samples,
            "fold_count": folds,
            "initial_train_fraction": initial_train_fraction,
            "latest_price_date_in_cohort": latest_price_date,
            "unsupported_fee_schedule_events": sum(
                item.get("unsupported_fee_schedule_events", 0) for item in results
            ),
            "reference_size_rejections": sum(
                item.get("reference_size_rejections", 0) for item in results
            ),
            "results": results,
            "cross_symbol_summary": cross_symbol_summary,
            "methodology": {
                "validation": (
                    "Sequential, non-overlapping out-of-sample test folds. Each later fold "
                    "has a longer expanding information history. No random shuffling."
                ),
                "model_training": (
                    "The score model is a frozen, pre-specified rule set; no parameters or "
                    "weights are fitted on any test fold."
                ),
                "point_in_time_data": (
                    "Stock indicators are rebuilt from the prefix available on each signal "
                    "date. Possible >15% raw-price discontinuities reset that stock's clean "
                    "history as of that date; a later discontinuity cannot change earlier folds."
                ),
                "buy_entry": "Next recorded session open after a completed daily-close signal.",
                "buy_exit": "Fixed horizon close at 5, 10 or 20 sessions from the signal date.",
                "buy_costs": {
                    "model_version": NepalEquityTransactionCostModel.version,
                    "reference_trade_notional_npr": float(
                        VALIDATION_REFERENCE_TRADE_NOTIONAL_NPR
                    ),
                    "share_quantity": (
                        "Whole shares are floored from NPR 100,000 reference notional "
                        "using the slippage-adjusted next-session open."
                    ),
                    "broker_commission": (
                        "Effective-dated NEPSE commission tier and minimum transaction "
                        "charge, applied to each full BUY and SELL notional."
                    ),
                    "sebon_share_fee_rate": float(
                        NepalEquityTransactionCostModel.sebon_fee_rate
                    ),
                    "dp_transfer_fee_npr": float(
                        NepalEquityTransactionCostModel.dp_fixed_fee
                    ),
                    "dp_fee_applies_to": ["BUY", "SELL"],
                    "slippage_bps_per_side": SLIPPAGE_BPS,
                    "return_basis": (
                        "(exit notional less SELL fees) / "
                        "(entry notional plus BUY fees) - 1"
                    ),
                    "capital_gains_tax_included": False,
                },
                "cooldown": (
                    "Signals for the same stock and direction are spaced by at least 20 "
                    "sessions, including across adjacent folds, to avoid overlapping event outcomes."
                ),
                "benchmark": "Matched NEPSE Index return is a benchmark only, not a tradable asset.",
                "portfolio_simulation": False,
                "corporate_action_adjusted": False,
                "survivorship_bias_controlled": False,
                "limitations": [
                    "This is an event-study of a frozen rules model, not a capital-constrained portfolio simulation.",
                    "The current active ordinary-share universe does not remove delisted-security survivorship bias.",
                    "Raw prices are not corporate-action adjusted; possible discontinuities are quarantined point-in-time.",
                    "The fee model excludes capital-gains tax and is not a substitute for broker contract notes or actual settlement charges.",
                    "Fold consistency and historical returns are not proof of future profitability.",
                ],
            },
        }

    @staticmethod
    def _summarize_returns(values: list[float]) -> dict[str, Any]:
        if not values:
            return {
                "samples": 0,
                "mean_return_pct": None,
                "median_return_pct": None,
                "std_dev_pct": None,
                "win_rate_pct": None,
                "negative_return_share_pct": None,
                "profit_factor": None,
            }
        positives = [value for value in values if value > 0]
        negatives = [value for value in values if value < 0]
        gross_profit = sum(positives)
        gross_loss = abs(sum(negatives))
        return {
            "samples": len(values),
            "mean_return_pct": round(mean(values) * 100.0, 4),
            "median_return_pct": round(median(values) * 100.0, 4),
            "std_dev_pct": (
                round(float(stdev(values)) * 100.0, 4)
                if len(values) > 1
                else None
            ),
            "win_rate_pct": round(len(positives) / len(values) * 100.0, 2),
            "negative_return_share_pct": round(len(negatives) / len(values) * 100.0, 2),
            "profit_factor": (
                round(gross_profit / gross_loss, 4)
                if gross_loss > 0
                else None
            ),
        }

    @staticmethod
    def _percent(value: Any) -> float | None:
        if isinstance(value, int | float):
            return round(float(value) * 100.0, 4)
        return None

    @staticmethod
    def _mean_field(rows: list[dict[str, Any]], field: str) -> float | None:
        values = [
            float(row[field])
            for row in rows
            if isinstance(row.get(field), int | float)
        ]
        return round(fmean(values), 4) if values else None

    @staticmethod
    def _methodology() -> dict[str, Any]:
        return {
            "validation": (
                "Per-stock chronological 70/30 holdout. The earlier observations "
                "provide indicator warm-up/development history; only the final 30% "
                "is evaluated."
            ),
            "buy_entry": "Next recorded session open after a completed daily-close signal.",
            "buy_exit": "Fixed horizon close at 5, 10 or 20 sessions from the signal date.",
            "buy_costs": {
                "model_version": NepalEquityTransactionCostModel.version,
                "reference_trade_notional_npr": float(
                    VALIDATION_REFERENCE_TRADE_NOTIONAL_NPR
                ),
                "broker_commission": (
                    "Effective-dated commission tier and minimum charge on each "
                    "executed BUY and SELL transaction."
                ),
                "sebon_share_fee_rate": float(
                    NepalEquityTransactionCostModel.sebon_fee_rate
                ),
                "dp_transfer_fee_npr": float(
                    NepalEquityTransactionCostModel.dp_fixed_fee
                ),
                "dp_fee_applies_to": ["BUY", "SELL"],
                "slippage_bps_per_side": SLIPPAGE_BPS,
                "capital_gains_tax_included": False,
                "return_basis": (
                    "(exit notional less SELL fees) / "
                    "(entry notional plus BUY fees) - 1"
                ),
            },
            "sell_interpretation": (
                "SELL signals are reviewed as potential exits for an existing long "
                "holding. Negative forward returns are favorable exit observations; "
                "no short selling is assumed."
            ),
            "sector_strength": (
                "Same-date median member-stock returns relative to NEPSE over "
                "20, 60 and 120 sessions."
            ),
            "benchmark_role": "NEPSE Index is a benchmark only and is never traded.",
            "portfolio_simulation": False,
            "corporate_action_adjusted": False,
            "survivorship_bias_controlled": False,
            "limitations": [
                "This ranks per-symbol event-study results; it does not simulate simultaneous positions, "
                "cash constraints, position sizing, stop/target execution or a portfolio equity curve.",
                "Historical source prices are raw and not corporate-action adjusted. "
                "Price discontinuities are flagged for review.",
                "The active-stock universe is used; delisted-stock survivorship bias is not removed.",
                "Historical outcomes are not a promise or probability of future returns.",
            ],
        }
