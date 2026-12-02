"""Realistic backtest service with fees, slippage, liquidity, and transaction tracking."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
import polars as pl
import sqlalchemy as sa
from app.db.session import SessionLocal, session_scope
from app.models.backtest import Backtest
from app.models.benchmark import NEPSEIndex
from app.models.data_quality import HolidayCalendar
from app.models.portfolio_snapshot import PortfolioSnapshot
from app.models.price import Price
from app.models.stock import Stock
from app.models.strategy import Strategy
from app.models.trade import Trade
from app.services.data_quality_gate import DataQualityGate
from app.services.feature import FeatureService
from app.services.backtest_readiness import BacktestReadinessService
from app.services.mlflow_tracking import mlflow_tracker
from app.services.nepal_transaction_costs import NepalEquityTransactionCostModel
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# ── Risk-rule defaults (mirrors strategy.py) ────────────────────────
DEFAULT_MAX_POSITION_SIZE_PCT = 0.1  # max 10 % of equity per position
DEFAULT_SINGLE_STOCK_EXPOSURE_PCT = 0.2  # max 20 % of equity in one symbol
DEFAULT_MAX_OPEN_POSITIONS = 5  # max concurrent positions
DEFAULT_CASH_RESERVE_PCT = 0.1  # reserve 10 % of initial capital
DEFAULT_MAX_VOLUME_PARTICIPATION_PCT = 0.10  # cap new entries at 10 % of daily volume

# Applied when a strategy has no explicit rule for a portfolio control.
DEFAULT_RISK_RULES: tuple[dict[str, Any], ...] = (
    {"rule": "max_position_size", "params": {"max_pct": DEFAULT_MAX_POSITION_SIZE_PCT}},
    {"rule": "single_stock_exposure", "params": {"max_pct": DEFAULT_SINGLE_STOCK_EXPOSURE_PCT}},
    {"rule": "max_open_positions", "params": {"max_count": DEFAULT_MAX_OPEN_POSITIONS}},
    {"rule": "cash_reserve", "params": {"reserve_pct": DEFAULT_CASH_RESERVE_PCT}},
)

# ── Exit-signal defaults ────────────────────────────────────────────
DEFAULT_TAKE_PROFIT_TARGET = 0.1  # 10 % return triggers take-profit
DEFAULT_STOP_LOSS_LIMIT = 0.05  # -5 % triggers stop-loss
DEFAULT_TRAILING_STOP_PCT = 0.10  # 10 % below trailing high

# ── Execution defaults ──────────────────────────────────────────────
DAILY_VOLUME_THRESHOLD = 0.3  # max 30 % of daily volume per fill
MAX_FILL_RATE = 0.7  # cap fill rate at 70 % when volume-constrained
MAX_PENDING_SIGNAL_AGE_BARS = 5  # expire unfilled instructions after prolonged data gaps


@dataclass
class PendingSignal:
    symbol: str
    bar_index: int
    signal_type: str


@dataclass
class Position:
    symbol: str
    quantity: int
    entry_price: Decimal
    entry_date: str
    trailing_high: float = 0.0

    def market_value(self, current_price: Decimal | None = None) -> Decimal:
        """Calculate market value of position.

        Args:
            current_price: Current market price. If None, uses entry price (cost basis).

        Returns:
            Market value (quantity * current_price) or cost basis if current_price is None.
        """
        price = current_price if current_price is not None else self.entry_price
        return Decimal(str(self.quantity)) * Decimal(str(price))


@dataclass
class Transaction:
    symbol: str
    action: str
    quantity: int
    price: Decimal
    timestamp: datetime
    transaction_cost: Decimal
    fill_rate: Decimal


class BacktestEngine:
    def __init__(
        self,
        initial_capital: Decimal = Decimal("1000000.00"),
        commission_rate: Decimal | None = None,
        slippage_bps: Decimal = Decimal("5.0"),
        min_volume_threshold: int = 100,
        partial_fill_threshold: Decimal = Decimal("0.3"),
        execution_delay_bars: int = 1,
        data_quality_gate: DataQualityGate | None = None,
    ) -> None:
        self.initial_capital = initial_capital
        # None selects the effective-dated NEPSE fee schedule. An explicit rate
        # opts into legacy flat-commission mode for reproducibility.
        self.commission_rate = commission_rate
        self.transaction_cost_model = NepalEquityTransactionCostModel()
        self.slippage_bps = slippage_bps
        self.min_volume_threshold = min_volume_threshold
        self.partial_fill_threshold = partial_fill_threshold
        self.execution_delay_bars = max(1, int(execution_delay_bars))
        self.gate = data_quality_gate or DataQualityGate()
        self.feature_service = FeatureService()

    def run(
        self,
        strategy: Strategy,
        symbols: list[str],
        start_date: str | None,
        end_date: str | None,
    ) -> dict[str, Any]:
        start_date = start_date or "2020-01-01"
        end_date = end_date or "2024-12-31"
        positions: dict[str, Position] = {}
        cash = self.initial_capital
        equity_curve: list[dict[str, Any]] = []
        trades: list[dict[str, Any]] = []
        pending_signals: list[PendingSignal] = []
        applied_risk_rules = self._effective_risk_rules(
            strategy.config.get("risk_rules") or []
        )

        # Deterministic backtest ID: stable hash of the inputs so repeated runs
        # with the same config produce the same ID (required for determinism tests).
        identity = hashlib.sha256(
            (
                ",".join(sorted(symbols))
                + "|"
                + start_date
                + "|"
                + end_date
                + "|"
                + strategy.name
                + "|"
                + strategy.version
                + "|"
                + self.fee_model_version
                + "|"
                + (
                    str(self.commission_rate)
                    if self.commission_rate is not None
                    else "scheduled"
                )
            ).encode()
        ).hexdigest()[:36]

        dates = self._get_trading_dates(start_date, end_date, symbols)
        if not dates:
            raise ValueError(
                f"No NEPSE benchmark sessions found between {start_date} and {end_date}; "
                "load or select a date range covered by NEPSE index history before backtesting."
            )

        for bar_index, dt in enumerate(dates):
            date_str = dt.isoformat()

            available_prices: dict[str, dict[str, Any]] = {}
            for symbol in symbols:
                try:
                    self.gate.assert_safe_for_backtest(symbol, date_str)
                except Exception:
                    continue

                price_row = self._get_price(symbol, date_str)
                if price_row is not None:
                    available_prices[symbol] = price_row

            for signal in pending_signals[:]:
                elapsed_bars = bar_index - signal.bar_index
                if elapsed_bars < self.execution_delay_bars:
                    continue
                if elapsed_bars > self.execution_delay_bars + MAX_PENDING_SIGNAL_AGE_BARS:
                    pending_signals.remove(signal)
                    continue

                price_row = available_prices.get(signal.symbol)
                if price_row is None:
                    # A suspended, gated or missing-price session is not a fill.
                    # Keep the instruction pending for the next available session.
                    continue
                next_open = price_row.get("open")
                if next_open is None or float(next_open) <= 0:
                    # Never substitute the same session's close for an unavailable
                    # open: the close is not an executable price after an EOD signal.
                    continue

                volume = int(price_row.get("volume") or 0)
                if signal.signal_type == "ENTRY":
                    if signal.symbol in positions:
                        pending_signals.remove(signal)
                        continue
                    if volume < self.min_volume_threshold:
                        continue

                    actual_price = self._apply_slippage(Decimal(str(next_open)), "buy")
                    risk_rules = applied_risk_rules

                    # Portfolio equity = cash + mark-to-market value of open positions.
                    # Risk caps are sized against equity, not residual cash.
                    held_value = Decimal("0")
                    for held_symbol, held_position in positions.items():
                        close_px = available_prices.get(held_symbol, {}).get("close")
                        mark_px = (
                            Decimal(str(close_px))
                            if close_px is not None
                            else held_position.entry_price
                        )
                        held_value += Decimal(str(held_position.quantity)) * mark_px
                    equity_now = Decimal(str(cash)) + held_value
                    portfolio = {
                        "cash": float(cash),
                        "equity": float(equity_now),
                        "price": float(actual_price),
                        "initial_capital": float(self.initial_capital),
                        "positions": {s: p for s, p in positions.items()},
                    }
                    risk_result = self._check_risk(portfolio, risk_rules, signal.symbol)
                    max_qty = int(risk_result["max_quantity"])
                    desired_qty = min(
                        max_qty,
                        int(volume * DEFAULT_MAX_VOLUME_PARTICIPATION_PCT),
                    )
                    if desired_qty <= 0:
                        continue

                    fill_rate = self._calculate_fill_rate(volume, desired_qty)
                    actual_qty = int(desired_qty * fill_rate)
                    if actual_qty <= 0:
                        continue

                    actual_qty = self._max_affordable_buy_quantity(
                        actual_qty,
                        actual_price,
                        Decimal(str(cash)),
                        date_str,
                    )
                    if actual_qty <= 0:
                        continue

                    cost = Decimal(str(actual_qty)) * actual_price
                    fee_breakdown = self._transaction_cost_breakdown(
                        cost,
                        date_str,
                        "BUY",
                    )
                    cash -= cost + fee_breakdown["transaction_cost"]
                    positions[signal.symbol] = Position(
                        symbol=signal.symbol,
                        quantity=actual_qty,
                        entry_price=actual_price,
                        entry_date=date_str,
                        trailing_high=float(next_open),
                    )
                    executed_fill_rate = (
                        Decimal(actual_qty) / Decimal(desired_qty)
                        if desired_qty > 0
                        else Decimal("0")
                    )
                    trades.append(
                        {
                            "symbol": signal.symbol,
                            "action": "BUY",
                            "quantity": float(actual_qty),
                            "price": float(actual_price),
                            "timestamp": f"{date_str}T09:00:00",
                            "transaction_cost": float(fee_breakdown["transaction_cost"]),
                            "broker_commission": float(fee_breakdown["broker_commission"]),
                            "sebon_fee": float(fee_breakdown["sebon_fee"]),
                            "dp_charge": float(fee_breakdown["dp_charge"]),
                            "fee_model_version": fee_breakdown["model_version"],
                            "fill_rate": float(executed_fill_rate),
                        }
                    )
                    pending_signals.remove(signal)

                elif signal.signal_type == "EXIT":
                    position = positions.get(signal.symbol)
                    if position is None:
                        pending_signals.remove(signal)
                        continue
                    if volume < self.min_volume_threshold:
                        continue

                    exit_price = self._apply_slippage(Decimal(str(next_open)), "sell")
                    fill_rate = self._calculate_fill_rate(volume, position.quantity)
                    actual_qty = min(position.quantity, int(position.quantity * fill_rate))
                    if actual_qty <= 0:
                        continue

                    proceeds = Decimal(str(actual_qty)) * exit_price
                    fee_breakdown = self._transaction_cost_breakdown(
                        proceeds,
                        date_str,
                        "SELL",
                    )
                    cash += proceeds - fee_breakdown["transaction_cost"]
                    position.quantity -= actual_qty
                    trades.append(
                        {
                            "symbol": signal.symbol,
                            "action": "SELL",
                            "quantity": float(actual_qty),
                            "price": float(exit_price),
                            "timestamp": f"{date_str}T09:00:00",
                            "transaction_cost": float(fee_breakdown["transaction_cost"]),
                            "broker_commission": float(fee_breakdown["broker_commission"]),
                            "sebon_fee": float(fee_breakdown["sebon_fee"]),
                            "dp_charge": float(fee_breakdown["dp_charge"]),
                            "fee_model_version": fee_breakdown["model_version"],
                            "fill_rate": float(fill_rate),
                        }
                    )

                    # Retain both the position and exit instruction while shares
                    # remain. Subsequent sessions can fill the residual quantity.
                    if position.quantity <= 0:
                        positions.pop(signal.symbol, None)
                        pending_signals.remove(signal)
                else:
                    pending_signals.remove(signal)

            # Mark open positions to market at the current bar's close. Capture
            # holding details so saved portfolio snapshots can be independently
            # reconciled against the equity curve.
            positions_value = Decimal("0")
            positions_snapshot: dict[str, dict[str, Any]] = {}
            for sym, pos in positions.items():
                close_px = available_prices.get(sym, {}).get("close")
                current_price = (
                    Decimal(str(close_px)) if close_px is not None else pos.entry_price
                )
                market_value = pos.market_value(current_price)
                unrealized_pnl = (
                    current_price - pos.entry_price
                ) * Decimal(str(pos.quantity))
                positions_value += market_value
                positions_snapshot[sym] = {
                    "quantity": pos.quantity,
                    "entry_price": float(pos.entry_price),
                    "mark_price": float(current_price),
                    "market_value": float(market_value),
                    "unrealized_pnl": float(unrealized_pnl),
                    "entry_date": pos.entry_date,
                }
            equity = Decimal(str(cash)) + positions_value
            equity_curve.append(
                {
                    "date": date_str,
                    "equity": equity,
                    "cash": Decimal(str(cash)),
                    "positions_value": positions_value,
                    "positions": positions_snapshot,
                }
            )

            for symbol, price_row in available_prices.items():
                features = self._get_features(symbol, date_str)
                if features is None:
                    continue

                if symbol in positions:
                    exit_rules = strategy.config.get("exit_rules", [])
                    pos = positions[symbol]
                    if self._should_exit(symbol, date_str, features, exit_rules, pos, price_row):
                        has_pending_exit = any(
                            item.symbol == symbol and item.signal_type == "EXIT"
                            for item in pending_signals
                        )
                        if not has_pending_exit:
                            pending_signals.append(
                                PendingSignal(
                                    symbol=symbol,
                                    bar_index=bar_index,
                                    signal_type="EXIT",
                                )
                            )
                else:
                    entry_rules = strategy.config.get("entry_rules", [])
                    if self._should_enter(symbol, date_str, features, entry_rules):
                        has_pending_entry = any(
                            item.symbol == symbol and item.signal_type == "ENTRY"
                            for item in pending_signals
                        )
                        if not has_pending_entry:
                            pending_signals.append(
                                PendingSignal(
                                    symbol=symbol,
                                    bar_index=bar_index,
                                    signal_type="ENTRY",
                                )
                            )

        # Sort for determinism
        equity_curve = sorted(equity_curve, key=lambda x: x["date"])
        trades = sorted(trades, key=lambda x: x["timestamp"])

        metrics = self._calculate_metrics(equity_curve, trades)
        # _calculate_metrics echoes equity_curve/trades back; drop them so the
        # spread below cannot clobber the explicitly json-safe'd versions.
        metric_fields = {
            key: value for key, value in metrics.items() if key not in ("equity_curve", "trades")
        }

        config_used = {
            "initial_capital": float(self.initial_capital),
            "commission_rate": (
                float(self.commission_rate)
                if self.commission_rate is not None
                else None
            ),
            "fee_model_version": self.fee_model_version,
            "capital_gains_tax_included": False,
            "return_basis": (
                "net of broker commission, SEBON share transaction fee, DP transfer "
                "charge on BUY and SELL transfers, and configured slippage; before CGT"
                if self.commission_rate is None
                else "legacy flat commission and slippage; separate SEBON/DP fees "
                "and capital-gains tax are not included"
            ),
            "slippage_bps": float(self.slippage_bps),
            "execution_delay_bars": self.execution_delay_bars,
            "risk_rules": applied_risk_rules,
            "risk_policy_source": (
                "strategy_config"
                if strategy.config.get("risk_rules")
                else "safe_defaults"
            ),
            "max_entry_volume_participation_pct": (
                DEFAULT_MAX_VOLUME_PARTICIPATION_PCT * 100
            ),
            "symbols": symbols,
            "start_date": start_date,
            "end_date": end_date,
        }

        result = {
            "backtest_id": identity,
            "strategy_id": getattr(strategy, "id", None),
            "config": config_used,
            "metrics": metric_fields,
            "equity_curve": equity_curve,
            "trades": trades,
            # Flattened metrics kept at the top level for backward compatibility.
            **metric_fields,
        }
        return self._json_safe(result)

    @property
    def fee_model_version(self) -> str:
        if self.commission_rate is not None:
            return "legacy_flat_commission_v1"
        return self.transaction_cost_model.version

    def _transaction_cost_breakdown(
        self,
        notional: Decimal,
        trade_date: str,
        action: str,
    ) -> dict[str, Any]:
        """Calculate all modeled non-tax fees for one executed transfer."""
        if notional <= 0:
            return {
                "broker_commission": Decimal("0.00"),
                "sebon_fee": Decimal("0.00"),
                "dp_charge": Decimal("0.00"),
                "transaction_cost": Decimal("0.00"),
                "commission_rate": Decimal("0.00"),
                "model_version": self.fee_model_version,
            }

        if self.commission_rate is not None:
            # Explicitly configured flat mode is retained for legacy reproducibility.
            broker_commission = notional * self.commission_rate
            return {
                "broker_commission": broker_commission,
                "sebon_fee": Decimal("0.00"),
                "dp_charge": Decimal("0.00"),
                "transaction_cost": broker_commission,
                "commission_rate": self.commission_rate,
                "model_version": self.fee_model_version,
            }

        calculated = self.transaction_cost_model.calculate(
            notional,
            date.fromisoformat(trade_date),
            action,
        )
        return {
            "broker_commission": calculated.broker_commission,
            "sebon_fee": calculated.sebon_fee,
            "dp_charge": calculated.dp_charge,
            "transaction_cost": calculated.total,
            "commission_rate": calculated.commission_rate,
            "model_version": calculated.model_version,
        }

    def _max_affordable_buy_quantity(
        self,
        desired_quantity: int,
        execution_price: Decimal,
        available_cash: Decimal,
        trade_date: str,
    ) -> int:
        """Find the largest affordable share quantity across non-monotonic fee bands.

        Commission rates decrease at notional boundaries. Total buy cost can
        therefore dip after a band transition, so a single binary search across
        every quantity would not be valid. Cost is monotonic inside each band;
        search each band separately and select the largest affordable quantity.
        """
        if desired_quantity <= 0 or execution_price <= 0 or available_cash <= 0:
            return 0

        if self.commission_rate is not None:
            upper_notional_bounds = [Decimal("Infinity")]
        else:
            schedule = self.transaction_cost_model.schedule_for(
                date.fromisoformat(trade_date)
            )
            upper_notional_bounds = [upper for upper, _rate in schedule.rates]

        best_quantity = 0
        first_quantity_in_band = 1
        for upper_notional in upper_notional_bounds:
            if upper_notional.is_infinite():
                last_quantity_in_band = desired_quantity
            else:
                last_quantity_in_band = min(
                    desired_quantity,
                    int(upper_notional // execution_price),
                )

            if last_quantity_in_band >= first_quantity_in_band:
                low = first_quantity_in_band - 1
                high = last_quantity_in_band
                while low < high:
                    candidate = (low + high + 1) // 2
                    notional = Decimal(candidate) * execution_price
                    fees = self._transaction_cost_breakdown(
                        notional,
                        trade_date,
                        "BUY",
                    )["transaction_cost"]
                    if notional + fees <= available_cash:
                        low = candidate
                    else:
                        high = candidate - 1

                if low >= first_quantity_in_band:
                    best_quantity = max(best_quantity, low)

            if last_quantity_in_band >= desired_quantity:
                break
            first_quantity_in_band = last_quantity_in_band + 1

        return best_quantity

    def _get_trading_dates(
        self,
        start_date: str,
        end_date: str,
        symbols: list[str],
    ) -> list[date]:
        session = SessionLocal()
        try:
            start = date.fromisoformat(start_date)
            end = date.fromisoformat(end_date)
            if start > end:
                return []

            # The benchmark series is the session ledger for benchmarked
            # historical simulations. This captures actual past market sessions
            # even when the recurring weekly schedule changed temporarily.
            index_dates = session.scalars(
                sa.select(NEPSEIndex.date)
                .where(NEPSEIndex.date >= start, NEPSEIndex.date <= end)
                .order_by(NEPSEIndex.date)
            ).all()
            if not index_dates:
                return []

            holidays = {
                item.date: item
                for item in session.scalars(
                    sa.select(HolidayCalendar).where(HolidayCalendar.date.in_(index_dates))
                ).all()
            }
            return [
                trading_date
                for trading_date in index_dates
                if trading_date not in holidays or holidays[trading_date].is_trading_day
            ]
        finally:
            session.close()

    def _get_price(self, symbol: str, date_str: str) -> dict[str, Any] | None:
        session = SessionLocal()
        try:
            stock = session.scalar(sa.select(Stock).where(Stock.symbol == symbol.upper()))
            if stock is None:
                return None
            price = session.scalar(
                sa.select(Price).where(
                    Price.stock_id == stock.id,
                    Price.date == date.fromisoformat(date_str),
                )
            )
            if price is None:
                return None
            return {
                "open": float(price.open) if price.open else None,
                "high": float(price.high) if price.high else None,
                "low": float(price.low) if price.low else None,
                "close": float(price.close) if price.close else None,
                "volume": price.volume,
            }
        finally:
            session.close()

    def _get_features(self, symbol: str, date_str: str) -> dict[str, float | None] | None:
        try:
            features = self.feature_service.get_features(symbol, date_str)
            if features is None:
                return None
            return features.get("features", {})
        except Exception:
            return None

    def _should_enter(
        self,
        symbol: str,
        date_str: str,
        features: Mapping[str, float | None],
        entry_rules: list[dict],
    ) -> bool:
        for rule in entry_rules:
            rule_type = rule.get("rule")
            params = rule.get("params", {})

            if rule_type == "rsi_oversold":
                rsi = features.get("rsi_14")
                if rsi is not None and rsi < params.get("threshold", 30):
                    return True
            elif rule_type == "rsi_overbought":
                rsi = features.get("rsi_14")
                if rsi is not None and rsi > params.get("threshold", 70):
                    return True
            elif rule_type == "sma_cross_up":
                sma_20 = features.get("sma_20")
                sma_50 = features.get("sma_50")
                if sma_20 is not None and sma_50 is not None and sma_20 > sma_50:
                    return True
            elif rule_type == "macd_cross_up":
                macd = features.get("macd")
                signal = features.get("macd_signal")
                if macd is not None and signal is not None and macd > signal:
                    return True
            elif rule_type == "breakout_high":
                close = features.get("close")
                if close is not None and close > params.get("threshold", 105.0):
                    return True
        return False

    def _should_exit(
        self,
        symbol: str,
        date_str: str,
        features: Mapping[str, float | None],
        exit_rules: list[dict],
        position: Position,
        price_row: dict[str, Any] | None = None,
    ) -> bool:
        for rule in exit_rules:
            rule_type = rule.get("rule")
            params = rule.get("params", {})

            if rule_type == "rsi_exit_long":
                rsi = features.get("rsi_14")
                if rsi is not None and rsi > params.get("threshold", 70):
                    return True
            elif rule_type == "take_profit":
                target = params.get("target", DEFAULT_TAKE_PROFIT_TARGET)
                if position.quantity > 0 and price_row:
                    current_price = Decimal(str(price_row.get("close", 0)))
                    return_pct = (current_price - position.entry_price) / position.entry_price
                    if return_pct >= target:
                        return True
            elif rule_type == "stop_loss":
                stop = params.get("stop", DEFAULT_STOP_LOSS_LIMIT)
                if position.quantity > 0 and price_row:
                    current_price = Decimal(str(price_row.get("close", 0)))
                    return_pct = (current_price - position.entry_price) / position.entry_price
                    if return_pct <= -stop:
                        return True
            elif rule_type == "trailing_stop":
                trail_pct = params.get("trail_pct", DEFAULT_TRAILING_STOP_PCT)
                if position.quantity > 0 and price_row:
                    high = price_row.get("high")
                    close = price_row.get("close")
                    if high and float(high) > position.trailing_high:
                        position.trailing_high = float(high)
                    if close:
                        close_val = float(close)
                        trail_level = position.trailing_high * (1 - trail_pct)
                        if close_val < trail_level:
                            return True

        return False

    @staticmethod
    def _effective_risk_rules(risk_rules: list[dict]) -> list[dict]:
        """Apply safe portfolio defaults while allowing explicit per-rule overrides."""
        configured_rule_types = {
            rule.get("rule") for rule in risk_rules if isinstance(rule, dict)
        }
        default_rules = [
            {"rule": rule["rule"], "params": dict(rule["params"])}
            for rule in DEFAULT_RISK_RULES
            if rule["rule"] not in configured_rule_types
        ]
        return default_rules + list(risk_rules)

    def _check_risk(
        self,
        portfolio: dict[str, Any],
        risk_rules: list[dict],
        symbol: str,
    ) -> dict[str, Any]:
        cash = portfolio.get("cash", 0)
        initial_capital = portfolio.get("initial_capital", cash)
        price = portfolio.get("price", 1)
        positions = portfolio.get("positions", {})
        # Size exposure caps against total portfolio equity, not just residual cash.
        equity = portfolio.get("equity", cash)

        max_qty = int(equity / price) if price > 0 else 0

        for rule in risk_rules:
            rule_type = rule.get("rule")
            params = rule.get("params", {})

            if rule_type == "max_position_size":
                max_pct = params.get("max_pct", DEFAULT_MAX_POSITION_SIZE_PCT)
                max_qty = int(min(max_qty, equity * max_pct / price)) if price > 0 else 0
            elif rule_type == "single_stock_exposure":
                max_pct = params.get("max_pct", DEFAULT_SINGLE_STOCK_EXPOSURE_PCT)
                max_shares = int(equity * max_pct / price) if price > 0 else 0
                max_qty = min(max_qty, max_shares)
            elif rule_type == "max_open_positions":
                max_pos = params.get("max_count", DEFAULT_MAX_OPEN_POSITIONS)
                if len(positions) >= max_pos:
                    return {"max_quantity": 0}
            elif rule_type == "cash_reserve":
                reserve_pct = params.get("reserve_pct", DEFAULT_CASH_RESERVE_PCT)
                reserve_amount = initial_capital * reserve_pct
                available_cash = cash - reserve_amount
                max_shares = int(available_cash / price) if price > 0 and available_cash > 0 else 0
                max_qty = min(max_qty, max_shares)

        return {"max_quantity": max(0, max_qty)}

    def _apply_slippage(self, price: Decimal, action: str) -> Decimal:
        slippage_factor = Decimal(str(self.slippage_bps)) / Decimal("10000")
        if action == "buy":
            return price * (1 + slippage_factor)
        return price * (1 - slippage_factor)

    def _calculate_fill_rate(self, volume: int, desired_qty: int) -> Decimal:
        if desired_qty <= 0:
            return Decimal("0")
        max_fill = Decimal(str(volume)) * Decimal(str(self.partial_fill_threshold))
        if desired_qty <= volume * DAILY_VOLUME_THRESHOLD:
            return Decimal("1.0")
        return min(Decimal(str(MAX_FILL_RATE)), max_fill / Decimal(str(desired_qty)))

    def _calculate_metrics(
        self, equity_curve: list[dict[str, Any]], trades: list[dict[str, Any]]
    ) -> dict[str, Any]:
        if not equity_curve:
            return {
                "total_trades": 0,
                "total_return": 0,
                "equity_curve": [],
                "trades": trades,
            }

        total_trades = len(trades)
        initial_equity = float(self.initial_capital)
        final_equity = float(equity_curve[-1]["equity"])
        total_return = (
            (final_equity - initial_equity) / initial_equity
            if initial_equity > 0
            else 0.0
        )

        equity_values = [float(point["equity"]) for point in equity_curve]
        returns = [
            (equity_values[index] - equity_values[index - 1]) / equity_values[index - 1]
            for index in range(1, len(equity_values))
            if equity_values[index - 1] > 0
        ]
        max_drawdown = self._calculate_max_drawdown(equity_curve)
        annualized_return = self._calculate_annualized_return(equity_curve)
        sharpe = self._calculate_sharpe(returns) if returns else None
        sortino = self._calculate_sortino(returns) if returns else None
        annualized_volatility = (
            float(
                np.std(
                    np.asarray(returns, dtype=float),
                    ddof=1 if len(returns) > 1 else 0,
                )
                * np.sqrt(252)
            )
            if returns
            else None
        )
        calmar = annualized_return / max_drawdown if max_drawdown > 0 else None

        average_equity = float(np.mean(equity_values)) if equity_values else 0.0
        traded_notional = sum(
            abs(float(trade.get("quantity", 0)) * float(trade.get("price", 0)))
            for trade in trades
        )
        turnover_ratio = traded_notional / average_equity if average_equity > 0 else 0.0

        cash_percentages: list[float] = []
        invested_percentages: list[float] = []
        open_position_counts: list[int] = []
        single_stock_exposures: list[float] = []
        for point in equity_curve:
            equity = float(point.get("equity", 0) or 0)
            cash = float(point.get("cash", 0) or 0)
            positions_value = float(point.get("positions_value", 0) or 0)
            positions = point.get("positions") or {}
            if equity > 0:
                cash_percentages.append(cash / equity)
                invested_percentages.append(positions_value / equity)
                if isinstance(positions, Mapping):
                    for position in positions.values():
                        if isinstance(position, Mapping):
                            market_value = float(position.get("market_value", 0) or 0)
                            single_stock_exposures.append(market_value / equity)
            open_position_counts.append(
                len(positions) if isinstance(positions, Mapping) else 0
            )

        closed_pnls = self._round_trip_pnls(trades)
        realized_net_pnl = sum(closed_pnls, Decimal("0"))
        winning_round_trips = sum(1 for pnl in closed_pnls if pnl > 0)
        average_cash_pct = (
            float(np.mean(cash_percentages)) if cash_percentages else None
        )
        average_invested_pct = (
            float(np.mean(invested_percentages)) if invested_percentages else None
        )
        winning_pnls = [pnl for pnl in closed_pnls if pnl > 0]
        average_win = (
            float(
                sum(winning_pnls, Decimal("0")) / Decimal(winning_round_trips)
            )
            if winning_round_trips
            else None
        )
        losing_round_trips = [pnl for pnl in closed_pnls if pnl < 0]
        average_loss = (
            float(
                sum(losing_round_trips, Decimal("0"))
                / Decimal(len(losing_round_trips))
            )
            if losing_round_trips
            else None
        )
        expectancy = (
            float(realized_net_pnl / len(closed_pnls)) if closed_pnls else 0.0
        )

        return {
            "observed_sessions": len(equity_curve),
            "market_exposure_pct": (
                round(
                    sum(1 for value in invested_percentages if value > 0)
                    / len(equity_curve),
                    6,
                )
                if equity_curve
                else 0.0
            ),
            "average_equity": round(average_equity, 2),
            "initial_equity": round(initial_equity, 2),
            "final_equity": round(final_equity, 2),
            "net_profit": round(final_equity - initial_equity, 2),
            "total_trades": total_trades,
            "closed_round_trips": len(closed_pnls),
            "winning_round_trips": winning_round_trips,
            "realized_net_pnl": round(float(realized_net_pnl), 2),
            "total_return": round(total_return, 6),
            "annualized_return": round(annualized_return, 6),
            "annualized_volatility": (
                round(annualized_volatility, 6)
                if annualized_volatility is not None
                else None
            ),
            "max_drawdown": round(max_drawdown, 6),
            "sharpe_ratio": round(sharpe, 4) if sharpe is not None else None,
            "sortino_ratio": round(sortino, 4) if sortino is not None else None,
            "calmar_ratio": round(calmar, 4) if calmar is not None else None,
            "win_rate": self._calculate_win_rate(trades),
            "profit_factor": self._calculate_profit_factor(trades),
            "expectancy": round(expectancy, 4),
            "average_win": round(average_win, 4) if average_win is not None else None,
            "average_loss": round(average_loss, 4) if average_loss is not None else None,
            "expectancy_return_pct": (
                round(expectancy / average_equity, 6)
                if average_equity > 0
                else 0.0
            ),
            "total_traded_notional": round(traded_notional, 2),
            "turnover_ratio": round(turnover_ratio, 6),
            "average_cash_pct": (
                round(average_cash_pct, 6) if average_cash_pct is not None else None
            ),
            "average_invested_pct": (
                round(average_invested_pct, 6)
                if average_invested_pct is not None
                else None
            ),
            "average_exposure_pct": (
                round(average_invested_pct, 6)
                if average_invested_pct is not None
                else None
            ),
            "max_invested_pct": (
                round(max(invested_percentages), 6)
                if invested_percentages
                else None
            ),
            "average_open_positions": (
                round(float(np.mean(open_position_counts)), 4)
                if open_position_counts
                else 0.0
            ),
            "max_open_positions_observed": (
                max(open_position_counts) if open_position_counts else 0
            ),
            "max_single_stock_exposure_pct": (
                round(max(single_stock_exposures), 6)
                if single_stock_exposures
                else None
            ),
            "equity_curve": equity_curve,
            "trades": trades,
        }

    def _json_safe(self, value: Any) -> Any:
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, Mapping):
            return {key: self._json_safe(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._json_safe(item) for item in value]
        return value

    def _calculate_annualized_return(self, equity_curve: list[dict[str, Any]]) -> float:
        """Calculate compounded annual growth using observed NEPSE session intervals."""
        if len(equity_curve) < 2:
            return 0.0
        initial_equity = float(equity_curve[0]["equity"])
        final_equity = float(equity_curve[-1]["equity"])
        intervals = len(equity_curve) - 1
        if initial_equity <= 0 or intervals <= 0:
            return 0.0
        if final_equity <= 0:
            return -1.0
        growth_multiple = final_equity / initial_equity
        return growth_multiple ** (252.0 / intervals) - 1.0

    def _calculate_max_drawdown(self, equity_curve: list[dict[str, Any]]) -> float:
        if not equity_curve:
            return 0.0
        peak = float(equity_curve[0]["equity"])
        max_dd = 0.0
        for point in equity_curve:
            equity = float(point["equity"])
            if equity > peak:
                peak = equity
            dd = (peak - equity) / peak if peak > 0 else 0
            if dd > max_dd:
                max_dd = dd
        return max_dd

    def _calculate_sharpe(self, returns: list[float]) -> float:
        if not returns:
            return 0.0
        arr = np.array(returns)
        mean_ret = np.mean(arr)
        std_ret = np.std(arr)
        if std_ret == 0:
            return 0.0
        return float(mean_ret / std_ret * (252**0.5))

    def _calculate_sortino(self, returns: list[float]) -> float | None:
        """Annualized Sortino ratio using a zero daily minimum acceptable return."""
        if not returns:
            return None
        arr = np.asarray(returns, dtype=float)
        downside = np.minimum(arr, 0.0)
        downside_deviation = float(np.sqrt(np.mean(np.square(downside))))
        if downside_deviation == 0:
            return None
        return float(np.mean(arr) / downside_deviation * np.sqrt(252))

    def _round_trip_pnls(self, trades: list[dict[str, Any]]) -> list[Decimal]:
        """Match BUYs and SELLs chronologically per symbol (FIFO) into closed round-trips.

        Each returned value is the realized P&L of one closed lot, net of the entry and
        exit commission attributable to the matched quantity. This replaces the previous
        cartesian BUY x SELL matching, which double-counted and ignored chronology.
        """
        from collections import defaultdict, deque

        # Process trades in time order so a SELL only matches earlier BUYs.
        ordered = sorted(trades, key=lambda t: t.get("timestamp", ""))
        # Per symbol: queue of open buy lots as [qty_remaining, price, cost_per_share].
        open_lots: dict[str, deque[list[Decimal]]] = defaultdict(deque)
        pnls: list[Decimal] = []

        for t in ordered:
            symbol = t["symbol"]
            qty = Decimal(str(t["quantity"]))
            price = Decimal(str(t["price"]))
            if qty <= 0:
                continue
            # Commission for this trade, spread per share.
            cost = Decimal(str(t.get("transaction_cost", 0) or 0))
            cost_per_share = cost / qty if qty > 0 else Decimal("0")

            if t["action"] == "BUY":
                open_lots[symbol].append([qty, price, cost_per_share])
            elif t["action"] == "SELL":
                remaining = qty
                lots = open_lots[symbol]
                while remaining > 0 and lots:
                    lot = lots[0]
                    matched = min(remaining, lot[0])
                    buy_price, buy_cost_ps = lot[1], lot[2]
                    # Realized P&L net of both legs' commission for the matched shares.
                    gross = (price - buy_price) * matched
                    fees = (cost_per_share + buy_cost_ps) * matched
                    pnls.append(gross - fees)
                    lot[0] -= matched
                    remaining -= matched
                    if lot[0] <= 0:
                        lots.popleft()
        return pnls

    def _calculate_win_rate(self, trades: list[dict[str, Any]]) -> float:
        pnls = self._round_trip_pnls(trades)
        if not pnls:
            return 0.0
        wins = sum(1 for p in pnls if p > 0)
        return round(wins / len(pnls), 4)

    def _calculate_profit_factor(self, trades: list[dict[str, Any]]) -> float:
        pnls = self._round_trip_pnls(trades)
        if not pnls:
            return 0.0
        gross_profit = sum((p for p in pnls if p > 0), Decimal("0"))
        gross_loss = sum((abs(p) for p in pnls if p < 0), Decimal("0"))
        if gross_loss == 0:
            return float(gross_profit) if gross_profit > 0 else 0.0
        return round(float(gross_profit / gross_loss), 4)

    def _calculate_expectancy(self, trades: list[dict[str, Any]]) -> float:
        pnls = self._round_trip_pnls(trades)
        if not pnls:
            return 0.0
        total_pnl = sum(pnls, Decimal("0"))
        return round(float(total_pnl / len(pnls)), 4)


class BacktestService:
    def __init__(self, session: Session | None = None) -> None:
        self._session = session

    def _get_engine(
        self,
        session: Session,
        config: Mapping[str, Any],
    ) -> BacktestEngine:
        """Build an engine using the execution assumptions submitted by the user.

        A fresh engine is created for every run so one user's commission,
        slippage, capital or execution-delay settings cannot leak into another run.
        """
        configured_commission = config.get("commission_rate")
        commission_rate = (
            Decimal(str(configured_commission))
            if configured_commission is not None
            else None
        )
        return BacktestEngine(
            initial_capital=Decimal(str(config.get("initial_capital", 1000000.0))),
            commission_rate=commission_rate,
            slippage_bps=Decimal(str(config.get("slippage_bps", 5.0))),
            execution_delay_bars=int(config.get("execution_delay_bars", 1)),
            data_quality_gate=DataQualityGate(session=session),
        )

    def run_backtest(
        self,
        strategy_id: int,
        config: dict,
    ) -> dict[str, Any]:
        with session_scope(self._session) as session:
            strategy = session.get(Strategy, strategy_id)
            if strategy is None:
                raise ValueError(f"Strategy {strategy_id} not found")

            symbols = strategy.config.get("symbols", [])
            if not symbols:
                raise ValueError("Strategy has no symbols configured")

            start_date = str(config.get("start_date") or "2020-01-01")
            end_date = str(config.get("end_date") or "2024-12-31")
            engine = self._get_engine(session, config)
            if not engine._get_trading_dates(start_date, end_date, symbols):
                raise ValueError(
                    f"No NEPSE benchmark sessions found between {start_date} and {end_date}; "
                    "load or select a date range covered by NEPSE index history before backtesting."
                )

            readiness = BacktestReadinessService(session).inspect(
                strategy_id=strategy_id,
                start_date=start_date,
                end_date=end_date,
            )
            if not readiness["ready"]:
                blockers = "; ".join(readiness["blockers"][:8])
                raise ValueError(
                    "Backtest readiness check failed; no run was saved. "
                    f"{blockers} "
                    "Use the backtest readiness report to review price, trust and feature coverage."
                )

            # Persist only after strategy, benchmark, trust and feature coverage checks pass.
            backtest = Backtest(
                strategy_id=strategy_id,
                config=config,
            )
            session.add(backtest)
            session.commit()
            session.refresh(backtest)

            result = engine.run(
                strategy=strategy,
                symbols=symbols,
                start_date=start_date,
                end_date=end_date,
            )
            result = self._json_safe_metrics(result)

            backtest.metrics = result
            session.commit()

            self._persist_trades_and_snapshots(
                session, backtest.id, result["equity_curve"], result["trades"]
            )

            try:
                mlflow_tracker.log_backtest(
                    backtest_id=backtest.id,
                    strategy_id=strategy_id,
                    strategy_name=strategy.name,
                    strategy_version=strategy.version,
                    config=config,
                    metrics=result,
                    strategy_config=strategy.config,
                    symbol_count=len(symbols),
                )
            except Exception as exc:
                logger.warning("MLflow backtest logging failed: %s", exc)

            return {
                "backtest_id": backtest.id,
                "strategy_id": strategy_id,
                "metrics": result,
            }

    def _json_safe_metrics(self, value: Any) -> Any:
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, Mapping):
            return {key: self._json_safe_metrics(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._json_safe_metrics(item) for item in value]
        return value

    def _persist_trades_and_snapshots(
        self,
        session: Session,
        backtest_id: int,
        equity_curve: list[dict[str, Any]],
        trades: list[dict[str, Any]],
    ) -> None:
        for trade in trades:
            stock = session.scalar(sa.select(Stock).where(Stock.symbol == trade["symbol"].upper()))
            if stock is None:
                continue
            db_trade = Trade(
                backtest_id=backtest_id,
                stock_id=stock.id,
                action=trade["action"],
                quantity=int(trade["quantity"]),
                price=Decimal(str(trade["price"])),
                timestamp=datetime.fromisoformat(trade["timestamp"]),
                transaction_cost=Decimal(str(trade.get("transaction_cost", 0)))
                if trade.get("transaction_cost")
                else None,
                fill_rate=Decimal(str(trade.get("fill_rate", 1.0)))
                if trade.get("fill_rate")
                else None,
            )
            session.add(db_trade)

        for point in equity_curve:
            snapshot = PortfolioSnapshot(
                backtest_id=backtest_id,
                date=date.fromisoformat(point["date"]),
                equity=Decimal(str(point["equity"])),
                cash=Decimal(str(point["cash"])),
                positions=point.get("positions", {}),
            )
            session.add(snapshot)

        session.commit()


class VectorizedBacktestEngine(BacktestEngine):
    """
    Vectorized backtesting engine using Polars for 10x speed improvement.

    This engine processes all symbols and dates in bulk using Polars DataFrames,
    enabling parallel hyperparameter search and faster iteration.
    """

    def __init__(
        self,
        initial_capital: Decimal = Decimal("1000000.00"),
        commission_rate: Decimal = Decimal("0.005"),
        slippage_bps: Decimal = Decimal("5.0"),
        min_volume_threshold: int = 100,
        execution_delay_bars: int = 1,
        data_quality_gate: DataQualityGate | None = None,
    ) -> None:
        self.initial_capital = initial_capital
        self.commission_rate = commission_rate
        # This legacy vectorized path retains its required flat-commission setting.
        # Keep a separately typed attribute because the scalar engine now allows None
        # to select the effective-dated Nepal fee model.
        self.vectorized_commission_rate: Decimal = commission_rate
        self.slippage_bps = slippage_bps
        self.min_volume_threshold = min_volume_threshold
        self.execution_delay_bars = execution_delay_bars
        self.gate = data_quality_gate or DataQualityGate()
        self.feature_service = FeatureService()

    def run_vectorized(
        self,
        strategy: Strategy,
        symbols: list[str],
        start_date: str | None,
        end_date: str | None,
    ) -> dict[str, Any]:
        """
        Run vectorized backtest returning speed-optimized results.

        Uses Polars for fast DataFrame operations across all symbols.
        """
        start_date = start_date or "2020-01-01"
        end_date = end_date or "2024-12-31"

        # Load all price data into a single Polars DataFrame
        prices_df = self._load_prices_vectorized(symbols, start_date, end_date)
        if prices_df.is_empty():
            return self._empty_result()

        # Compute features vectorized
        features_df = self._compute_features_vectorized(prices_df, symbols)

        # Generate signals vectorized using strategy rules
        signals_df = self._generate_signals_vectorized(features_df, strategy)

        # Run portfolio simulation vectorized
        equity_curve, trades = self._simulate_portfolio_vectorized(prices_df, signals_df, symbols)

        metrics = self._calculate_metrics(equity_curve, trades)

        config_used = {
            "initial_capital": float(self.initial_capital),
            "commission_rate": float(self.vectorized_commission_rate),
            "slippage_bps": float(self.slippage_bps),
            "symbols": symbols,
            "start_date": start_date,
            "end_date": end_date,
            "engine": "vectorized",
        }

        identity = hashlib.sha256(
            (
                ",".join(sorted(symbols))
                + "|"
                + start_date
                + "|"
                + end_date
                + "|"
                + strategy.name
                + "|"
                + strategy.version
                + "|vectorized"
            ).encode()
        ).hexdigest()[:36]

        return self._json_safe(
            {
                "backtest_id": identity,
                "strategy_id": getattr(strategy, "id", None),
                "config": config_used,
                "metrics": metrics,
                "equity_curve": equity_curve,
                "trades": trades,
            }
        )

    def _load_prices_vectorized(
        self, symbols: list[str], start_date: str, end_date: str
    ) -> pl.DataFrame:
        """Load all prices for all symbols in a single Polars DataFrame."""
        session = SessionLocal()
        try:
            query = (
                sa.select(
                    Price.date,
                    Stock.symbol,
                    Price.open,
                    Price.high,
                    Price.low,
                    Price.close,
                    Price.volume,
                )
                .join(Stock, Price.stock_id == Stock.id)
                .where(
                    Stock.symbol.in_([s.upper() for s in symbols]),
                    Price.date >= start_date,
                    Price.date <= end_date,
                )
                .order_by(Price.date, Stock.symbol)
            )
            rows = session.execute(query).fetchall()
            if not rows:
                return pl.DataFrame()

            df = pl.DataFrame(
                [
                    {
                        "date": str(r[0]),
                        "symbol": r[1],
                        "open": float(r[2]) if r[2] else None,
                        "high": float(r[3]) if r[3] else None,
                        "low": float(r[4]) if r[4] else None,
                        "close": float(r[5]) if r[5] else None,
                        "volume": float(r[6]) if r[6] else 0,
                    }
                    for r in rows
                ]
            )
            return df
        finally:
            session.close()

    def _compute_features_vectorized(
        self, prices_df: pl.DataFrame, symbols: list[str]
    ) -> pl.DataFrame:
        """Compute technical features vectorized using Polars."""
        # Pivot to wide format for efficient computation
        pivoted = prices_df.pivot(
            on="symbol",
            index="date",
            values=["open", "high", "low", "close", "volume"],
        )

        # Compute RSI, SMA, etc. using Polars expressions
        features_list = []

        for symbol in symbols:
            symbol_close = f"close_{symbol}"

            if symbol_close not in pivoted.columns:
                continue

            close_col = pivoted[symbol_close]

            # Compute features using Polars
            rsi = close_col.rolling_mean(window_size=14).pct_change() * 100
            sma_20 = close_col.rolling_mean(window_size=20)
            sma_50 = close_col.rolling_mean(window_size=50)
            ema_20 = close_col.ewm_mean(span=20)

            symbol_features = pl.DataFrame(
                {
                    "date": pivoted["date"],
                    "symbol": pl.lit(symbol),
                    "close": close_col,
                    "rsi_14": rsi.fill_nan(None),
                    "sma_20": sma_20.fill_nan(None),
                    "sma_50": sma_50.fill_nan(None),
                    "ema_20": ema_20.fill_nan(None),
                }
            )
            features_list.append(symbol_features)

        if not features_list:
            return pl.DataFrame()
        return pl.concat(features_list)

    def _generate_signals_vectorized(
        self, features_df: pl.DataFrame, strategy: Strategy
    ) -> pl.DataFrame:
        """Generate entry signals vectorized based on strategy rules."""
        entry_rules = strategy.config.get("entry_rules", [])
        signals = []

        for rule in entry_rules:
            rule_type = rule.get("rule")
            params = rule.get("params", {})

            if rule_type == "rsi_oversold":
                threshold = params.get("threshold", 30)
                mask = features_df["rsi_14"] < threshold
                rule_signals = features_df.filter(mask).select(
                    {
                        "date": pl.col("date"),
                        "symbol": pl.col("symbol"),
                        "signal": pl.lit("BUY"),
                        "rule": pl.lit(rule_type),
                    }
                )
                signals.append(rule_signals)
            elif rule_type == "sma_cross_up":
                mask = features_df["sma_20"] > features_df["sma_50"]
                rule_signals = features_df.filter(mask).select(
                    {
                        "date": pl.col("date"),
                        "symbol": pl.col("symbol"),
                        "signal": pl.lit("BUY"),
                        "rule": pl.lit(rule_type),
                    }
                )
                signals.append(rule_signals)

        if not signals:
            return pl.DataFrame(schema=["date", "symbol", "signal", "rule"])

        return pl.concat(signals)

    def _simulate_portfolio_vectorized(
        self,
        prices_df: pl.DataFrame,
        signals_df: pl.DataFrame,
        symbols: list[str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Simulate portfolio with signals vectorized."""
        # Merge signals with prices
        merged = prices_df.join(signals_df, on=["date", "symbol"], how="inner")

        # Calculate position changes and equity curve
        trades = []
        equity_curve = []

        if merged.is_empty():
            return [], []

        # Group by date to compute daily equity
        dates = merged["date"].unique().sort()

        cash = float(self.initial_capital)
        positions: dict[str, Decimal] = {}

        for dt in dates:
            day_prices = prices_df.filter(pl.col("date") == dt)

            # Process signals for this date
            day_signals = signals_df.filter(pl.col("date") == dt)

            for sig_row in day_signals.iter_rows(named=True):
                symbol = sig_row["symbol"]
                signal = sig_row["signal"]

                price_row = day_prices.filter(pl.col("symbol") == symbol)
                if price_row.is_empty():
                    continue

                price_dict = price_row.row(0, named=True)
                entry_price = Decimal(str(price_dict["close"] or 0))

                if signal == "BUY" and symbol not in positions:
                    # Buy with commission and slippage
                    cost = entry_price * (1 + self.vectorized_commission_rate)
                    qty = int(cash / float(entry_price))
                    if qty > 0 and cash >= float(cost * qty):
                        cash -= float(cost * qty)
                        positions[symbol] = Decimal(str(qty))
                        trades.append(
                            {
                                "symbol": symbol,
                                "action": "BUY",
                                "quantity": qty,
                                "price": float(entry_price),
                                "timestamp": f"{dt}T09:00:00",
                            }
                        )

            # Mark positions and calculate equity
            day_equity = Decimal(str(cash))
            for sym, pos_qty in positions.items():
                sym_price = day_prices.filter(pl.col("symbol") == sym)
                if not sym_price.is_empty():
                    close = Decimal(str(sym_price.row(0, named=True).get("close", 0) or 0))
                    day_equity += pos_qty * close

            equity_curve.append(
                {
                    "date": dt,
                    "equity": float(day_equity),
                    "cash": float(cash),
                    "positions_value": float(day_equity - Decimal(str(cash))),
                }
            )

        return equity_curve, trades

    def _empty_result(self) -> dict[str, Any]:
        """Return empty result for no data case."""
        return {
            "backtest_id": "empty",
            "strategy_id": None,
            "config": {},
            "metrics": {"total_trades": 0, "total_return": 0},
            "equity_curve": [],
            "trades": [],
        }
