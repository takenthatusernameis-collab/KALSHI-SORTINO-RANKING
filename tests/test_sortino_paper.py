import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree

# Importing runner installs the validated methodology overlays on the core.
import runner  # noqa: F401
from sortino_paper import (
    PaperDatabase,
    apply_new_funding,
    candle_close,
    choose_ranked,
    build_rankings,
    daily_returns,
    market_is_perpetual,
    open_positions,
    parse_timestamp,
    sortino_ratio,
    perform_daily_rebalance,
    render_equity_curve_svg,
    render_drawdown_curve_svg,
    utc_rebalance_due,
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

    def test_utc_rebalance_gate_handles_aware_datetimes(self):
        before = datetime(2026, 12, 8, 4, 59, tzinfo=timezone.utc)
        due = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
        local_due = datetime.fromisoformat("2026-12-08T07:00:00+02:00")
        self.assertFalse(utc_rebalance_due(before))
        self.assertTrue(utc_rebalance_due(due))
        self.assertTrue(utc_rebalance_due(local_due))

    def test_only_no_expiry_perp_tickers_are_perpetuals(self):
        self.assertTrue(market_is_perpetual({"ticker": "KXBTCPERP"}))
        self.assertFalse(market_is_perpetual({"ticker": "KXWTIFUTURE"}))
        self.assertFalse(market_is_perpetual({"ticker": "KXBRENTFUTURE"}))
        self.assertFalse(market_is_perpetual({"ticker": "KXNEWPERP", "expiration_ts": "2036-06-01T00:00:00Z"}))
        self.assertFalse(market_is_perpetual({"ticker": "KXNEWFUTURE", "expiration_ts": None}))

    def test_quote_placeholders_without_size_are_rejected(self):
        bid, ask, bid_size, ask_size = valid_quotes({
            "bid": "100", "ask": "101",
            "bid_size_fp": "0", "ask_size_fp": "0",
        })
        self.assertIsNone(bid)
        self.assertIsNone(ask)
        self.assertIsNone(bid_size)
        self.assertIsNone(ask_size)

    def test_single_pair_selection_uses_highest_and_lowest_sortino(self):
        ranked = [{"ticker": f"T{i}", "sortino": 10-i} for i in range(10)]
        current = {
            item["ticker"]: {"mark": Decimal("100"), "market": {"schedule": None}}
            for item in ranked
        }
        longs, shorts = choose_ranked(ranked, current)
        self.assertEqual([x["ticker"] for x in longs], ["T0"])
        self.assertEqual([x["ticker"] for x in shorts], ["T9"])
        self.assertEqual(len(longs), 1)
        self.assertEqual(len(shorts), 1)

    def test_single_pair_selection_requires_two_tradable_markets(self):
        ranked = [{"ticker": "ONLY", "sortino": 1.0}]
        current = {
            "ONLY": {"mark": Decimal("100"), "market": {"schedule": None}}
        }
        longs, shorts = choose_ranked(ranked, current)
        self.assertEqual(longs, [])
        self.assertEqual(shorts, [])

    def test_63_return_gate_and_rolling_63_observation_sample(self):
        with tempfile.TemporaryDirectory() as temp:
            db = PaperDatabase(Path(temp) / "history.sqlite3")
            start_ts = 1_790_000_000
            cutoff_ts = start_ts + 100 * 86400

            def candles_for(return_count):
                price = Decimal("100")
                rows = []
                for index in range(return_count + 1):
                    if index:
                        price *= Decimal("1.01") if index % 2 else Decimal("0.995")
                    rows.append({
                        "end_period_ts": start_ts + index * 86400,
                        "price": {"close": str(price)},
                    })
                return rows

            for ticker, return_count in (
                ("NEW62PERP", 62),
                ("NEW63PERP", 63),
                ("MATURE80PERP", 80),
            ):
                db.upsert_market({"ticker": ticker, "status": "active"})
                db.upsert_candles(ticker, candles_for(return_count), cutoff_ts)

            ranked = build_rankings(db, [
                {"ticker": "NEW62PERP"},
                {"ticker": "NEW63PERP"},
                {"ticker": "MATURE80PERP"},
            ], cutoff_ts)
            by_ticker = {item["ticker"]: item for item in ranked}
            self.assertNotIn("NEW62PERP", by_ticker)
            self.assertEqual(by_ticker["NEW63PERP"]["observations"], 63)
            self.assertEqual(by_ticker["NEW63PERP"]["available_observations"], 63)
            self.assertEqual(by_ticker["MATURE80PERP"]["observations"], 63)
            self.assertEqual(by_ticker["MATURE80PERP"]["available_observations"], 80)
            db.close()

    def test_rolling_sortino_ignores_returns_older_than_latest_63(self):
        with tempfile.TemporaryDirectory() as temp:
            db = PaperDatabase(Path(temp) / "rolling.sqlite3")
            start_ts = 1_790_000_000
            cutoff_ts = start_ts + 100 * 86400
            common_window = [
                0.012 if index % 4 else -0.006
                for index in range(63)
            ]

            def candles_for(returns):
                price = Decimal("100")
                rows = [{
                    "end_period_ts": start_ts,
                    "price": {"close": str(price)},
                }]
                for index, value in enumerate(returns, 1):
                    price *= Decimal(str(1.0 + value))
                    rows.append({
                        "end_period_ts": start_ts + index * 86400,
                        "price": {"close": str(price)},
                    })
                return rows

            histories = {
                "OLD_WINNER_PERP": [0.20] * 17 + common_window,
                "OLD_LOSER_PERP": [-0.10] * 17 + common_window,
            }
            for ticker, returns in histories.items():
                db.upsert_market({"ticker": ticker, "status": "active"})
                db.upsert_candles(ticker, candles_for(returns), cutoff_ts)

            ranked = build_rankings(db, [
                {"ticker": "OLD_WINNER_PERP"},
                {"ticker": "OLD_LOSER_PERP"},
            ], cutoff_ts)
            by_ticker = {item["ticker"]: item for item in ranked}
            self.assertEqual(by_ticker["OLD_WINNER_PERP"]["observations"], 63)
            self.assertEqual(by_ticker["OLD_LOSER_PERP"]["observations"], 63)
            self.assertAlmostEqual(
                by_ticker["OLD_WINNER_PERP"]["sortino"],
                by_ticker["OLD_LOSER_PERP"]["sortino"],
                places=10,
            )
            db.close()




class HumanReadableCurveTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            {"snapshot_ts": 1_790_000_000, "equity": "1000.00"},
            {"snapshot_ts": 1_790_000_300, "equity": "1010.00"},
            {"snapshot_ts": 1_790_000_600, "equity": "990.00"},
        ]

    def test_equity_curve_is_valid_svg_with_initial_capital_and_latest_nav(self):
        svg = render_equity_curve_svg(self.rows, Decimal("1000"))
        root = ElementTree.fromstring(svg)
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertIn("Equity Curve", svg)
        self.assertIn("Initial capital: 1000.00 USD", svg)
        self.assertIn("Latest: 990.0000 USD", svg)
        self.assertIn("3 observations", svg)
        self.assertIn("<polyline", svg)

    def test_drawdown_curve_shows_peak_to_trough_loss(self):
        svg = render_drawdown_curve_svg(self.rows, Decimal("1000"))
        root = ElementTree.fromstring(svg)
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertIn("Maximum observed drawdown: -1.980%", svg)
        self.assertIn("<polyline", svg)

    def test_single_observation_produces_a_valid_equity_chart(self):
        svg = render_equity_curve_svg(self.rows[:1], Decimal("1000"))
        root = ElementTree.fromstring(svg)
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertIn("1 observations", svg)



class DailyRebalanceTests(unittest.TestCase):
    def test_existing_positions_are_preserved_when_no_eligible_pair_exists(self):
        with tempfile.TemporaryDirectory() as temp:
            db = PaperDatabase(Path(temp) / "rebalance.sqlite3")
            db.set_cash(Decimal("1000"))
            now = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
            now_ts = int(now.timestamp())
            db.connection.execute("""
                INSERT INTO positions(ticker,side,quantity,entry_price,entry_ts,rebalance_date,
                    is_open,funding_pnl,entry_source)
                VALUES('OLDPERP','long','1','100',?,'2026-12-08',1,'0','legacy-test')
            """, (now_ts - 86400,))
            market = {
                "ticker": "OLDPERP",
                "status": "active",
                "bid": "99",
                "ask": "101",
                "bid_size_fp": "100",
                "ask_size_fp": "100",
                "schedule": None,
                "liquidation_mark_price": {
                    "price": "100",
                    "ts_ms": now_ts * 1000,
                },
            }
            current = {
                "OLDPERP": {"market": market, "mark": Decimal("100")}
            }

            opened, status = perform_daily_rebalance(db, [], current, now)

            self.assertFalse(opened)
            self.assertIn("no_eligible_long_short_pair", status)
            positions = db.open_positions()
            self.assertEqual(len(positions), 1)
            self.assertEqual(positions[0]["ticker"], "OLDPERP")
            unchanged = db.connection.execute(
                "SELECT is_open,exit_price FROM positions WHERE ticker='OLDPERP'"
            ).fetchone()
            self.assertEqual(unchanged["is_open"], 1)
            self.assertIsNone(unchanged["exit_price"])
            self.assertEqual(db.connection.execute(
                "SELECT COUNT(*) FROM trades WHERE event='CLOSE'"
            ).fetchone()[0], 0)
            diagnostic = db.connection.execute("""
                SELECT outcome,open_positions_before,open_positions_after
                FROM rebalance_diagnostics WHERE strategy_path='equal_exposure'
            """).fetchone()
            self.assertEqual(diagnostic["outcome"], "no_eligible_pair")
            self.assertEqual(diagnostic["open_positions_before"], 1)
            self.assertEqual(diagnostic["open_positions_after"], 1)
            db.close()


class FundingLedgerTests(unittest.TestCase):
    def test_open_positions_requires_both_sides_and_equal_side_notional(self):
        with tempfile.TemporaryDirectory() as temp:
            db = PaperDatabase(Path(temp) / "paper.sqlite3")
            db.set_cash(Decimal("1000"))
            now_ts = int(datetime.now(timezone.utc).timestamp())
            def market():
                return {
                    "status": "active",
                    "bid": "99",
                    "ask": "101",
                    "bid_size_fp": "100",
                    "ask_size_fp": "100",
                    "minimum_quantity_fp": "0.01",
                    "fractional_trading_enabled": True,
                    "schedule": None,
                    "liquidation_mark_price": {
                        "price": "100", "ts_ms": now_ts * 1000,
                    },
                }
            current = {
                "LONG": {"market": market(), "mark": Decimal("100")},
                "SHORT": {"market": market(), "mark": Decimal("100")},
            }
            opened = open_positions(
                db, [{"ticker": "LONG"}], [{"ticker": "SHORT"}],
                current, now_ts, "2026-12-08",
            )
            self.assertEqual(opened, 2)
            positions = db.open_positions()
            self.assertEqual({row["side"] for row in positions}, {"long", "short"})
            exposures = {
                row["side"]: Decimal(row["quantity"]) * Decimal(row["entry_price"])
                for row in positions
            }
            self.assertAlmostEqual(float(exposures["long"]), 500.0, places=4)
            self.assertAlmostEqual(float(exposures["short"]), 500.0, places=4)
            db.close()

    def test_one_sided_open_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            db = PaperDatabase(Path(temp) / "paper.sqlite3")
            db.set_cash(Decimal("1000"))
            now_ts = int(datetime.now(timezone.utc).timestamp())
            market = {
                "status": "active", "bid": "99", "ask": "101",
                "bid_size_fp": "100", "ask_size_fp": "100",
                "minimum_quantity_fp": "1000",
                "fractional_trading_enabled": False, "schedule": None,
                "liquidation_mark_price": {"price": "100", "ts_ms": now_ts * 1000},
            }
            current = {
                "LONG": {"market": {**market, "minimum_quantity_fp": "1"}, "mark": Decimal("100")},
                "SHORT": {"market": market, "mark": Decimal("100")},
            }
            opened = open_positions(
                db, [{"ticker": "LONG"}], [{"ticker": "SHORT"}],
                current, now_ts, "2026-12-08",
            )
            self.assertEqual(opened, 0)
            self.assertEqual(db.open_positions(), [])
            db.close()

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
