"""Pure, testable risk controls for the ZAREX paper-trading engine."""
from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import Dict


def _finite_positive(name: str, value: float) -> float:
    value = float(value)
    if not isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be finite and greater than zero")
    return value


def calculate_long_position_size(
    *,
    cash: float,
    equity: float,
    market_price: float,
    atr: float,
    risk_pct: float,
    max_allocation_pct: float,
    fee_rate: float,
    slippage_rate: float,
    stop_atr_multiple: float = 2.0,
    target_atr_multiple: float = 3.0,
) -> Dict[str, float]:
    """Size a long paper position with fees/slippage included in stop risk.

    Percent arguments use percentage points (e.g. 0.5 means 0.5%).
    Stop-gap risk cannot be bounded by a simulated stop order and is not hidden.
    """
    cash = _finite_positive("cash", cash)
    equity = _finite_positive("equity", equity)
    market_price = _finite_positive("market_price", market_price)
    atr = _finite_positive("atr", atr)
    risk_pct = float(risk_pct)
    max_allocation_pct = float(max_allocation_pct)
    fee_rate = float(fee_rate)
    slippage_rate = float(slippage_rate)
    stop_atr_multiple = _finite_positive("stop_atr_multiple", stop_atr_multiple)
    target_atr_multiple = _finite_positive("target_atr_multiple", target_atr_multiple)

    if not (0.1 <= risk_pct <= 1.0):
        raise ValueError("risk_pct must be between 0.1% and 1.0%")
    if not (5.0 <= max_allocation_pct <= 25.0):
        raise ValueError("max_allocation_pct must be between 5% and 25%")
    if not (0.0 <= fee_rate <= 0.01 and 0.0 <= slippage_rate <= 0.01):
        raise ValueError("fee_rate and slippage_rate must be between 0 and 1%")

    entry_price = market_price * (1.0 + slippage_rate)
    stop_distance = stop_atr_multiple * atr
    stop_price = entry_price - stop_distance
    if not isfinite(stop_price) or stop_price <= 0:
        raise ValueError("ATR stop distance is too large relative to the entry price")

    stressed_exit = stop_price * (1.0 - slippage_rate)
    entry_fee_per_unit = entry_price * fee_rate
    exit_fee_per_unit = stressed_exit * fee_rate
    loss_per_unit = entry_price - stressed_exit + entry_fee_per_unit + exit_fee_per_unit
    if not isfinite(loss_per_unit) or loss_per_unit <= 0:
        raise ValueError("Could not calculate a valid stop-loss risk per unit")

    risk_budget = equity * (risk_pct / 100.0)
    qty_by_risk = risk_budget / loss_per_unit
    qty_by_allocation = (equity * (max_allocation_pct / 100.0)) / entry_price
    qty_by_cash = cash / (entry_price * (1.0 + fee_rate))
    quantity = min(qty_by_risk, qty_by_allocation, qty_by_cash)
    if not isfinite(quantity) or quantity <= 0:
        raise ValueError("Calculated quantity is not valid")

    notional = quantity * entry_price
    entry_fee = notional * fee_rate
    estimated_stop_loss = quantity * loss_per_unit
    return {
        "quantity": quantity,
        "entry_price": entry_price,
        "stop_price": stop_price,
        "target_price": entry_price + target_atr_multiple * atr,
        "notional": notional,
        "entry_fee": entry_fee,
        "required_cash": notional + entry_fee,
        "risk_budget": risk_budget,
        "estimated_stop_loss": estimated_stop_loss,
        "loss_per_unit": loss_per_unit,
    }


def is_candle_fresh(candle_time: str, *, max_age_minutes: int = 45,
                    now: datetime | None = None) -> bool:
    """Return False for missing, malformed, future, or stale candle timestamps."""
    if not candle_time:
        return False
    try:
        parsed = datetime.fromisoformat(str(candle_time).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.astimezone(timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        age_seconds = (current.astimezone(timezone.utc) - parsed).total_seconds()
        return 0.0 <= age_seconds <= max_age_minutes * 60.0
    except (TypeError, ValueError, OverflowError):
        return False


def daily_loss_limit_breached(start_equity: float, current_equity: float,
                              loss_fraction: float = 0.02) -> bool:
    """Check marked-to-market loss against the first complete UTC-day reference."""
    start_equity = float(start_equity)
    current_equity = float(current_equity)
    loss_fraction = float(loss_fraction)
    if not (isfinite(start_equity) and start_equity > 0):
        return True
    if not (isfinite(current_equity) and 0.0 <= loss_fraction <= 1.0):
        return True
    return current_equity <= start_equity * (1.0 - loss_fraction)


def find_bracket_exit(candles, *, stop_price: float, target_price: float,
                      after_time: str | datetime | None = None):
    """Find the first stop/target touch in completed candles after entry.

    When a candle touches both levels, the stop is assumed to fill first
    (conservative, since OHLC bars do not reveal intrabar price order).
    Stop gaps fill at the worse opening price; target gaps fill at the better
    opening price. Returns None when neither level was touched.
    """
    stop_price = _finite_positive("stop_price", stop_price)
    target_price = _finite_positive("target_price", target_price)
    if target_price <= stop_price:
        raise ValueError("target_price must be greater than stop_price")

    def parse_time(value):
        if isinstance(value, datetime):
            parsed = value
        else:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    threshold = parse_time(after_time) if after_time is not None else None
    parsed_candles = []
    for candle in candles:
        try:
            candle_time = parse_time(candle["time"])
            opening = _finite_positive("candle open", candle["open"])
            high = _finite_positive("candle high", candle["high"])
            low = _finite_positive("candle low", candle["low"])
            close = _finite_positive("candle close", candle["close"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid OHLC candle: {exc}") from exc
        if high < max(opening, close, low) or low > min(opening, close, high):
            raise ValueError("Invalid OHLC candle range")
        if threshold is None or candle_time > threshold:
            parsed_candles.append((candle_time, opening, high, low))

    for candle_time, opening, high, low in sorted(parsed_candles, key=lambda item: item[0]):
        if low <= stop_price:
            return {
                "reason": "stop",
                "price": min(opening, stop_price),
                "time": candle_time.isoformat(),
            }
        if high >= target_price:
            return {
                "reason": "target",
                "price": max(opening, target_price),
                "time": candle_time.isoformat(),
            }
    return None
