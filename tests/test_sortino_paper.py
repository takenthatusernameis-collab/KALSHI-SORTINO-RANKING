import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

# Importing runner installs the validated methodology overlays on the core.
import runner  # noqa: F401
from sortino_paper import (
    PaperDatabase,
    apply_new_funding,
    candle_close,
    choose_ranked,
    daily_returns,
    market_is_perpetual,
    parse_timestamp,
    sortino_ratio,
    valid_quotes,
)


class SortinoTests(unittest.TestCase):
    def test_sortino_uses_full_sample_downside_deviation(self):
        result = sortino_ratio([0.10, -0.05, 0.02, -0.01])
        self.assertIsNotNone(result)
        self.assertGreater(result, 0)

    def test_sortino_is_undefined_without_downside(self):
        self.assertIsNone(sortino_ratio([0.01, 0.02, 0.03]))

    def test_sortino_is_undefined_for_empty_input(self):
        self.assertIsNone(sortino_ratio([]))

    def test_consecutive_daily_returns(self):
        candles = [
            {"end_period_ts": 86400, "price": {"close": "100"}},
            {"end_period_ts": 172800, "price": {"close": "110"}},
        ]
        self.assertAlmostEqual(daily_returns(candles)[0], 0.10)

    def test_weekend_gap_is_geometrically_normalized(self):
        candles = [
            {"end_period_ts": 86400, "price": {"close": "100"}},
            {"end_period_ts": 4 * 86400, "price": {"close": "133.1"}},
        ]
        self.assertAlmostEqual(daily_returns(candles)[0], 0.10, places=10)

    def test_missing_close_is_not_filled_with_zero(self):
        candles = [
            {"end_period_ts": 86400, "price": {"close": "100"}},
            {"end_period_ts": 2 * 86400, "price": {"close": None}},
            {"end_period_ts": 3 * 86400, "price": {"close": "121"}},
        ]
        self.assertAlmostEqual(daily_returns(candles)[0], 0.10, places=10)
        self.assertEqual(len(daily_returns(candles)), 1)
        self.assertIsNone(candle_close(candles[1]))

    def test_gaps_over_seven_days_are_omitted(self):
        candles = [
            {"end_period_ts": 86400, "price": {"close": "100"}},
            {"end_period_ts": 10 * 86400, "price": {"close": "200"}},
        ]
        self.assertEqual(daily_returns(candles), [])

    def test_timestamp_parser_handles_iso_and_milliseconds(self):
        expected = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp())
        self.assertEqual(parse_timestamp("2026-06-01T00:00:00Z"), expected)
        self.assertEqual(parse_timestamp(expected * 1000), expected)

    def test_only_no_expiry_markets_are_perpetuals(self):
        self.assertTrue(market_is_perpetual({"ticker": "BTC-PERP"}))
        self.assertTrue(market_is_perpetual({"expiration_ts": None}))
        self.assertFalse(market_is_perpetual({"expiration_ts": "2036-06-01T00:00:00Z"}))

    def test_quote_placeholders_without_size_are_rejected(self):
        bid, ask, bid_size, ask_size = valid_quotes({
            "bid": "100", "ask": "101",
            "bid_size_fp": "0", "ask_size_fp": "0",
        })
        self.assertIsNone(bid)
        self.assertIsNone(ask)
        self.assertIsNone(bid_size)
        self.assertIsNone(ask_size)

    def test_tail_selection_is_long_highest_and_short_lowest(self):
        ranked = [{"ticker": f"T{i}", "sortino": 10-i} for i in range(10)]
        current = {
            item["ticker"]: {"mark": Decimal("100"), "market": {"schedule": None}}
            for item in ranked
        }
        longs, shorts = choose_ranked(ranked, Decimal("0.20"), current)
        self.assertEqual([x["ticker"] for x in longs], ["T0", "T1"])
        self.assertEqual([x["ticker"] for x in shorts], ["T9", "T8"])


class FundingLedgerTests(unittest.TestCase):
    def test_funding_is_applied_once_with_correct_long_short_sign(self):
        with tempfile.TemporaryDirectory() as temp:
            db = PaperDatabase(Path(temp) / "paper.sqlite3")
            db.set_cash(Decimal("1000"))
            db.upsert_market({"ticker": "TEST-PERP", "status": "active"})
            event_ts = 1_800_000_000
            for side in ("long", "short"):
                db.connection.execute("""
                    INSERT INTO positions(ticker,side,quantity,entry_price,entry_ts,rebalance_date,
                        is_open,funding_pnl,entry_source)
                    VALUES('TEST-PERP',?,?,?,?,'2026-12-01',1,'0','test')
                """, (side, "1", "100", event_ts - 1))
            db.upsert_funding("TEST-PERP", [{
                "funding_time": datetime.fromtimestamp(event_ts, timezone.utc).isoformat(),
                "funding_rate": "0.001",
                "mark_price": "100",
            }], event_ts)
            applied = apply_new_funding(db)
            self.assertEqual(applied, 2)
            self.assertEqual(db.cash(), Decimal("1000"))
            self.assertEqual(apply_new_funding(db), 0)
            rows = db.connection.execute(
                "SELECT side,funding_pnl FROM positions ORDER BY side"
            ).fetchall()
            values = {row["side"]: Decimal(row["funding_pnl"]) for row in rows}
            self.assertEqual(values["long"], Decimal("-0.100"))
            self.assertEqual(values["short"], Decimal("0.100"))
            db.close()


if __name__ == "__main__":
    unittest.main()
