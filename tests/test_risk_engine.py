import unittest
from datetime import datetime, timezone

from risk_engine import (
    calculate_long_position_size,
    daily_loss_limit_breached,
    find_bracket_exit,
    is_candle_fresh,
)


class RiskEngineTests(unittest.TestCase):
    def test_size_respects_risk_allocation_and_cash(self):
        result = calculate_long_position_size(
            cash=1_000, equity=10_000, market_price=100, atr=2,
            risk_pct=0.5, max_allocation_pct=15,
            fee_rate=0.001, slippage_rate=0.0005,
        )
        self.assertLessEqual(result["estimated_stop_loss"], result["risk_budget"] + 1e-9)
        self.assertLessEqual(result["notional"], 1_500 + 1e-9)
        self.assertLessEqual(result["required_cash"], 1_000 + 1e-9)
        self.assertGreater(result["quantity"], 0)

    def test_rejects_non_finite_and_unsafe_inputs(self):
        with self.assertRaises(ValueError):
            calculate_long_position_size(
                cash=1_000, equity=10_000, market_price=float("nan"), atr=2,
                risk_pct=0.5, max_allocation_pct=15,
                fee_rate=0.001, slippage_rate=0.0005,
            )
        with self.assertRaises(ValueError):
            calculate_long_position_size(
                cash=1_000, equity=10_000, market_price=10, atr=8,
                risk_pct=0.5, max_allocation_pct=15,
                fee_rate=0.001, slippage_rate=0.0005,
            )

    def test_daily_loss_includes_open_equity_drawdown(self):
        self.assertFalse(daily_loss_limit_breached(10_000, 9_850, 0.02))
        self.assertTrue(daily_loss_limit_breached(10_000, 9_800, 0.02))
        self.assertTrue(daily_loss_limit_breached(float("nan"), 9_900, 0.02))

    def test_candle_freshness(self):
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        self.assertTrue(is_candle_fresh("2026-12-16T11:30:00+00:00", now=now))
        self.assertFalse(is_candle_fresh("2026-12-16T10:00:00+00:00", now=now))
        self.assertFalse(is_candle_fresh("not-a-date", now=now))
        self.assertFalse(is_candle_fresh("2026-12-16T12:00:01+00:00", now=now))

    def test_stop_wins_when_both_levels_hit_in_same_candle(self):
        result = find_bracket_exit(
            [{"time": "2026-12-16T12:15:00Z", "open": 100, "high": 110,
              "low": 90, "close": 105}],
            stop_price=95, target_price=108,
        )
        self.assertEqual(result["reason"], "stop")
        self.assertEqual(result["price"], 95)

    def test_gap_through_stop_uses_worse_open(self):
        result = find_bracket_exit(
            [{"time": "2026-12-16T12:15:00Z", "open": 91, "high": 94,
              "low": 89, "close": 92}],
            stop_price=95, target_price=108,
        )
        self.assertEqual(result["price"], 91)

    def test_target_gap_uses_better_open(self):
        result = find_bracket_exit(
            [{"time": "2026-12-16T12:15:00Z", "open": 111, "high": 113,
              "low": 109, "close": 112}],
            stop_price=95, target_price=108,
        )
        self.assertEqual(result["reason"], "target")
        self.assertEqual(result["price"], 111)

    def test_bracket_ignores_candles_at_or_before_last_checked_time(self):
        result = find_bracket_exit(
            [{"time": "2026-12-16T12:15:00Z", "open": 100, "high": 110,
              "low": 90, "close": 105}],
            stop_price=95, target_price=108,
            after_time="2026-12-16T12:15:00+00:00",
        )
        self.assertIsNone(result)

    def test_bracket_rejects_malformed_ohlc(self):
        with self.assertRaises(ValueError):
            find_bracket_exit(
                [{"time": "2026-12-16T12:15:00Z", "open": 100, "high": 90,
                  "low": 95, "close": 101}],
                stop_price=95, target_price=108,
            )

    def test_bracket_uses_chronological_first_touch_even_if_input_unsorted(self):
        result = find_bracket_exit(
            [
                {"time": "2026-12-16T12:30:00Z", "open": 100, "high": 110,
                 "low": 99, "close": 109},
                {"time": "2026-12-16T12:15:00Z", "open": 100, "high": 101,
                 "low": 94, "close": 96},
            ],
            stop_price=95, target_price=108,
        )
        self.assertEqual(result["reason"], "stop")
        self.assertEqual(result["time"], "2026-12-16T12:15:00+00:00")

    def test_daily_loss_limit_invalid_fraction_fails_closed(self):
        self.assertTrue(daily_loss_limit_breached(10_000, 10_000, float("nan")))
        self.assertTrue(daily_loss_limit_breached(10_000, -1, 0.02))


if __name__ == "__main__":
    unittest.main()
