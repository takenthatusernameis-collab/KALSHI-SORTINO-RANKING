import csv
import json
import math
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import paired_portfolios as paired
import runner
import sortino_paper as core


def return_map(count=62, scale=0.01, phase=0.0):
    return {
        i: scale * (math.sin(i * 1.37 + phase) + 0.25 * math.cos(i * 0.43 + phase))
        for i in range(count)
    }


def candles_from_returns(values, start_ts=1_780_000_000):
    price = Decimal("100")
    rows = [{"end_period_ts": start_ts, "price": {"close": str(price)}}]
    for i, value in enumerate(values, 1):
        price *= Decimal(str(1.0 + value))
        rows.append({
            "end_period_ts": start_ts + i * 86400,
            "price": {"close": str(price)},
        })
    return rows


def sample_market():
    now_ts = int(datetime.now(timezone.utc).timestamp())
    return {
        "status": "active",
        "schedule": None,
        "bid": "99",
        "ask": "101",
        "bid_size_fp": "1000000",
        "ask_size_fp": "1000000",
        "minimum_quantity_fp": "0.001",
        "fractional_trading_enabled": True,
        "liquidation_mark_price": {"price": "100", "ts_ms": now_ts * 1000},
    }


class InverseVolatilitySizingTests(unittest.TestCase):
    def test_inverse_vol_weights_favour_the_lower_volatility_leg(self):
        long = return_map(scale=0.02, phase=0.1)
        short = return_map(scale=0.01, phase=1.2)
        result = paired.estimate_inverse_volatility_allocation(long, short)
        self.assertIsNotNone(result)
        self.assertLess(result["long_weight"], result["short_weight"])
        self.assertAlmostEqual(result["long_weight"] + result["short_weight"], 1.0, places=12)
        self.assertEqual(result["common_observations"], 62)

    def test_leverage_targets_equal_exposure_pair_volatility(self):
        long = return_map(scale=0.018, phase=0.2)
        short = return_map(scale=0.009, phase=1.1)
        result = paired.estimate_inverse_volatility_allocation(long, short)
        self.assertIsNotNone(result)
        if not result["leverage_capped"]:
            self.assertAlmostEqual(
                result["estimated_daily_volatility"],
                result["target_daily_volatility"],
                places=12,
            )
        else:
            self.assertLessEqual(result["leverage_used"], 5.0)

    def test_only_latest_62_aligned_returns_are_used(self):
        long = return_map(count=80, scale=0.02, phase=0.2)
        short = return_map(count=75, scale=0.01, phase=1.0)
        result = paired.estimate_inverse_volatility_allocation(long, short)
        self.assertIsNotNone(result)
        self.assertEqual(result["common_observations"], 62)

    def test_leverage_cap_is_applied_and_flagged(self):
        x = [math.sin(i * 1.17) + 0.4 * math.cos(i * 0.37) for i in range(62)]
        z = [math.sin(i * 2.03 + 0.4) + 0.3 * math.cos(i * 0.83) for i in range(62)]
        long = {i: 0.02 * a + 0.0001 * b for i, (a, b) in enumerate(zip(x, z))}
        short = {i: 0.01 * a + 0.0001 * b for i, (a, b) in enumerate(zip(x, z))}
        result = paired.estimate_inverse_volatility_allocation(long, short)
        self.assertIsNotNone(result)
        self.assertTrue(result["leverage_capped"])
        self.assertGreater(result["raw_leverage"], 5.0)
        self.assertEqual(result["leverage_used"], 5.0)
        self.assertLess(result["estimated_daily_volatility"], result["target_daily_volatility"])

    def test_fewer_than_30_common_returns_is_not_sized(self):
        self.assertIsNone(paired.estimate_inverse_volatility_allocation(
            return_map(count=29), return_map(count=29, phase=0.4)
        ))

    def test_zero_or_undefined_pair_volatility_is_rejected(self):
        flat = {i: 0.01 for i in range(62)}
        self.assertIsNone(paired.estimate_inverse_volatility_allocation(flat, flat))

    def test_daily_return_map_preserves_timestamp_alignment_and_gap_normalization(self):
        candles = [
            {"end_period_ts": 86400, "price": {"close": "100"}},
            {"end_period_ts": 4 * 86400, "price": {"close": "133.1"}},
        ]
        result = paired.daily_return_map(candles)
        self.assertEqual(list(result), [4 * 86400])
        self.assertAlmostEqual(result[4 * 86400], 0.10, places=10)


class InverseVolatilityPortfolioTests(unittest.TestCase):
    def test_rebalance_opens_two_independently_accounted_positions(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "paired.sqlite3")
            paired.ensure_schema(db)
            long_returns = [0.018 * math.sin(i * 1.31) + 0.003 * math.cos(i * 0.41) for i in range(62)]
            short_returns = [0.009 * math.sin(i * 0.73 + 0.8) + 0.002 * math.cos(i * 1.73) for i in range(62)]
            db.upsert_market({"ticker": "LONGPERP", "status": "active"})
            db.upsert_market({"ticker": "SHORTPERP", "status": "active"})
            db.upsert_candles("LONGPERP", candles_from_returns(long_returns), int(datetime.now(timezone.utc).timestamp()))
            db.upsert_candles("SHORTPERP", candles_from_returns(short_returns), int(datetime.now(timezone.utc).timestamp()))
            current = {
                "LONGPERP": {"market": sample_market(), "mark": Decimal("100")},
                "SHORTPERP": {"market": sample_market(), "mark": Decimal("100")},
            }
            now = datetime(2026, 12, 9, 5, 2, tzinfo=timezone.utc)
            ok, status = paired.rebalance_inverse_volatility(
                db, [{"ticker": "LONGPERP"}], [{"ticker": "SHORTPERP"}], current, now
            )
            self.assertTrue(ok, status)
            positions = paired.open_positions_for_path(db)
            self.assertEqual(len(positions), 2)
            self.assertEqual({p["side"] for p in positions}, {"long", "short"})
            gross = sum(Decimal(p["quantity"]) * Decimal(p["entry_price"]) for p in positions)
            allocation = db.connection.execute("SELECT * FROM inverse_allocations").fetchone()
            expected_gross = Decimal("1000") * Decimal(str(allocation["leverage_used"]))
            self.assertLessEqual(gross, expected_gross)
            self.assertGreater(gross, expected_gross * Decimal("0.999"))
            self.assertEqual(db.get_meta("inverse_last_rebalance_date"), "2026-12-09")
            # A second scheduled pass on the same UTC date is idempotent.
            ok_again, status_again = paired.rebalance_inverse_volatility(
                db, [{"ticker": "LONGPERP"}], [{"ticker": "SHORTPERP"}], current, now
            )
            self.assertFalse(ok_again)
            self.assertEqual(status_again, "inverse_already_rebalanced_today")
            self.assertEqual(len(paired.open_positions_for_path(db)), 2)
            db.close()

    def test_funding_event_is_applied_once_per_inverse_position(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "funding.sqlite3")
            paired.ensure_schema(db)
            db.set_meta("inverse_cash_usd", "1000")
            ts = 1_800_000_000
            cursor = db.connection.execute("""
                INSERT INTO inverse_positions(
                    ticker,side,quantity,entry_price,entry_ts,rebalance_date,is_open,
                    funding_pnl,entry_source,target_notional,leverage
                ) VALUES('LONGPERP','long','2','100',?,'2026-12-09',1,'0','test','200','1')
            """, (ts - 100,))
            db.connection.execute("""
                INSERT INTO funding_rates(ticker,funding_ts,funding_rate,mark_price)
                VALUES('LONGPERP',?,'0.001','100')
            """, (ts,))
            self.assertEqual(paired.apply_funding(db), 1)
            cash_after = Decimal(db.get_meta("inverse_cash_usd"))
            self.assertEqual(cash_after, Decimal("999.8"))
            self.assertEqual(paired.apply_funding(db), 0)
            self.assertEqual(Decimal(db.get_meta("inverse_cash_usd")), cash_after)
            db.close()

    def test_combined_ledger_contains_both_paths_equity_and_trade_events(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "ledger.sqlite3")
            paired.ensure_schema(db)
            ts = 1_800_000_000
            equal_values = {
                "cash": Decimal("1000"), "unrealized": Decimal("0"),
                "equity": Decimal("1000"), "long_exposure": Decimal("500"),
                "short_exposure": Decimal("500"), "net_exposure": Decimal("0"),
            }
            db.record_equity(ts, equal_values)
            inverse_values = {
                "cash": Decimal("1000"), "unrealized": Decimal("0"),
                "equity": Decimal("1000"), "long_exposure": Decimal("400"),
                "short_exposure": Decimal("600"), "net_exposure": Decimal("-200"),
            }
            paired.record_equity(db, ts, inverse_values)
            db.append_trade(ts, "OPEN", "LONGPERP", "long", Decimal("5"), Decimal("100"),
                            Decimal(0), 1, "equal test")
            paired._append_trade(db, ts, "OPEN", "SHORTPERP", "short", Decimal("6"),
                                 Decimal("100"), Decimal(0), 1, "inverse test")
            ledger = paired.build_combined_ledger_rows(db)
            self.assertEqual(sum(row[1] == "EQUITY" for row in ledger), 2)
            self.assertEqual(sum(row[1] == "OPEN" for row in ledger), 2)
            self.assertEqual(
                {row[2] for row in ledger},
                {"equal_exposure", "inverse_volatility_risk_matched"},
            )
            db.close()

    def test_report_exports_single_combined_trade_and_equity_ledger(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "reports.sqlite3")
            paired.ensure_schema(db)
            ts = 1_800_000_000
            db.record_equity(ts, {
                "cash": Decimal("1000"), "unrealized": Decimal("0"),
                "equity": Decimal("1000"), "long_exposure": Decimal("500"),
                "short_exposure": Decimal("500"), "net_exposure": Decimal("0"),
            })
            paired.record_equity(db, ts, {
                "cash": Decimal("1000"), "unrealized": Decimal("0"),
                "equity": Decimal("1000"), "long_exposure": Decimal("500"),
                "short_exposure": Decimal("500"), "net_exposure": Decimal("0"),
            })
            for ticker, side, quantity, target_notional in (
                ("LONGPERP", "long", "4", "400"),
                ("SHORTPERP", "short", "6", "600"),
            ):
                db.connection.execute("""
                    INSERT INTO inverse_positions(
                        ticker,side,quantity,entry_price,entry_ts,rebalance_date,is_open,
                        funding_pnl,entry_source,target_notional,leverage
                    ) VALUES(?,?,?,'100',?,'2026-12-13',1,'0','test',?,'1.2')
                """, (ticker, side, quantity, ts, target_notional))
            db.connection.execute("""
                INSERT INTO inverse_allocations(
                    rebalance_date,long_ticker,short_ticker,long_volatility,short_volatility,
                    long_weight,short_weight,raw_leverage,leverage_used,target_daily_volatility,
                    estimated_daily_volatility,common_observations,leverage_capped
                ) VALUES('2026-12-13','LONGPERP','SHORTPERP',0.01,0.02,0.4,0.6,1.2,1.2,0.01,0.01,62,0)
            """)
            db.append_trade(ts, "OPEN", "LONGPERP", "long", Decimal("5"), Decimal("100"),
                            Decimal(0), 1, "equal test")
            paired._append_trade(db, ts, "OPEN", "SHORTPERP", "short", Decimal("5"),
                                 Decimal("100"), Decimal(0), 1, "inverse test")
            report_dir = Path(temp) / "reports"
            with patch.object(paired, "REPORTS_DIR", report_dir):
                paired.export_reports(db, ts)
            with (report_dir / "portfolio_ledger.csv").open(newline="", encoding="utf-8") as handle:
                ledger = list(csv.DictReader(handle))
            self.assertEqual(sum(row["event_type"] == "EQUITY" for row in ledger), 2)
            self.assertEqual(sum(row["event_type"] == "OPEN" for row in ledger), 2)
            self.assertTrue((report_dir / "equity_curve.svg").is_file())
            inverse_equity = report_dir / "inverse_volatility_equity_curve.svg"
            inverse_drawdown = report_dir / "inverse_volatility_drawdown_curve.svg"
            self.assertTrue(inverse_equity.is_file())
            self.assertTrue(inverse_drawdown.is_file())
            self.assertIn("Inverse-Volatility Risk-Matched Equity", inverse_equity.read_text(encoding="utf-8"))
            self.assertIn("Inverse-Volatility Risk-Matched Drawdown", inverse_drawdown.read_text(encoding="utf-8"))
            status_text = (report_dir / "STATUS.md").read_text(encoding="utf-8")
            self.assertIn("inverse_volatility_equity_curve.svg", status_text)
            self.assertIn("inverse_volatility_drawdown_curve.svg", status_text)
            self.assertEqual(status_text.count("## Parallel portfolio comparison"), 1)
            self.assertNotIn("![Equal exposure and inverse-volatility risk-matched equity curves](equity_curve.svg)", status_text)
            self.assertIn("### Current inverse-volatility leg sizes", status_text)
            self.assertIn("| LONGPERP | long | 40.00% | 4 | 100 | 400.00 | 400.00 | 1.2000x |", status_text)
            self.assertIn("| SHORTPERP | short | 60.00% | 6 | 100 | 600.00 | 600.00 | 1.2000x |", status_text)
            self.assertLess(
                status_text.index("### Current inverse-volatility leg sizes"),
                status_text.index("### Inverse-volatility risk-matched equity path"),
            )
            # Re-exporting replaces the generated tail instead of duplicating it.
            paired.export_reports(db, ts)
            status_text = (report_dir / "STATUS.md").read_text(encoding="utf-8")
            self.assertEqual(status_text.count("## Parallel portfolio comparison"), 1)
            with (report_dir / "equity_curve.csv").open(newline="", encoding="utf-8") as handle:
                fields = next(csv.reader(handle))
            self.assertIn("equal_exposure_equity_usd", fields)
            self.assertIn("inverse_volatility_risk_matched_equity_usd", fields)
            db.close()


class AtomicRebalanceSafetyTests(unittest.TestCase):
    def _insert_equal_old_position(self, db, ts):
        db.set_cash(Decimal("1000"))
        db.connection.execute("""
            INSERT INTO positions(
                ticker,side,quantity,entry_price,entry_ts,rebalance_date,
                is_open,funding_pnl,entry_source
            ) VALUES('OLDPERP','long','1','100',?,'2026-12-08',1,'0','test')
        """, (ts - 100,))
        db.append_trade(
            ts - 100, "OPEN", "OLDPERP", "long", Decimal("1"), Decimal("100"),
            Decimal(0), 1, "existing position for atomicity test",
        )

    def _insert_inverse_old_position(self, db, ts):
        db.set_meta("inverse_cash_usd", "1000")
        db.set_meta("inverse_initial_equity_usd", "1000")
        db.connection.execute("""
            INSERT INTO inverse_positions(
                ticker,side,quantity,entry_price,entry_ts,rebalance_date,is_open,
                funding_pnl,entry_source,target_notional,leverage
            ) VALUES('OLDPERP','long','1','100',?,'2026-12-08',1,'0','test','100','1')
        """, (ts - 100,))
        paired._append_trade(
            db, ts - 100, "OPEN", "OLDPERP", "long", Decimal("1"),
            Decimal("100"), Decimal(0), 1, "existing position for atomicity test",
        )

    def test_equal_failed_replacement_rolls_back_close_and_keeps_old_book(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "equal-atomic.sqlite3")
            now = datetime(2026, 12, 19, 5, 2, tzinfo=timezone.utc)
            ts = int(now.timestamp())
            self._insert_equal_old_position(db, ts)
            db.set_meta("last_rebalance_date", "2026-12-18")

            long_market = sample_market()
            long_market["ask_size_fp"] = "0.001"
            short_market = sample_market()
            short_market["bid_size_fp"] = "0.001"
            current = {
                "OLDPERP": {"market": sample_market(), "mark": Decimal("100")},
                "LONGPERP": {"market": long_market, "mark": Decimal("100")},
                "SHORTPERP": {"market": short_market, "mark": Decimal("100")},
            }
            ranked = [
                {"ticker": "LONGPERP", "sortino": 1.0},
                {"ticker": "SHORTPERP", "sortino": -1.0},
            ]
            with patch.object(core, "build_rankings", return_value=ranked), patch.object(
                core, "choose_ranked", return_value=([ranked[0]], [ranked[1]])
            ):
                success, status = core.perform_daily_rebalance(
                    db, [], current, now
                )

            self.assertFalse(success)
            self.assertTrue(status.startswith("replacement_entry_rejected:"))
            positions = db.open_positions()
            self.assertEqual(len(positions), 1)
            self.assertEqual(positions[0]["ticker"], "OLDPERP")
            self.assertEqual(db.get_meta("last_rebalance_date"), "2026-12-18")
            self.assertEqual(db.connection.execute(
                "SELECT COUNT(*) FROM trades WHERE event='CLOSE'"
            ).fetchone()[0], 0)
            diagnostic = db.connection.execute("""
                SELECT outcome,details,open_positions_before,open_positions_after
                FROM rebalance_diagnostics WHERE strategy_path='equal_exposure'
            """).fetchone()
            self.assertEqual(diagnostic["outcome"], "replacement_entry_rejected")
            self.assertEqual(diagnostic["open_positions_before"], 1)
            self.assertEqual(diagnostic["open_positions_after"], 1)
            self.assertIn("insufficient_displayed_size", diagnostic["details"])
            db.close()

    def test_inverse_failed_replacement_rolls_back_close_and_keeps_old_book(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "inverse-atomic.sqlite3")
            paired.ensure_schema(db)
            now = datetime(2026, 12, 19, 5, 2, tzinfo=timezone.utc)
            ts = int(now.timestamp())
            self._insert_inverse_old_position(db, ts)

            long_returns = [
                0.018 * math.sin(i * 1.31) + 0.003 * math.cos(i * 0.41)
                for i in range(62)
            ]
            short_returns = [
                0.009 * math.sin(i * 0.73 + 0.8) + 0.002 * math.cos(i * 1.73)
                for i in range(62)
            ]
            db.upsert_candles(
                "LONGPERP", candles_from_returns(long_returns), ts
            )
            db.upsert_candles(
                "SHORTPERP", candles_from_returns(short_returns), ts
            )
            long_market = sample_market()
            long_market["ask_size_fp"] = "0.001"
            short_market = sample_market()
            short_market["bid_size_fp"] = "0.001"
            current = {
                "OLDPERP": {"market": sample_market(), "mark": Decimal("100")},
                "LONGPERP": {"market": long_market, "mark": Decimal("100")},
                "SHORTPERP": {"market": short_market, "mark": Decimal("100")},
            }

            success, status = paired.rebalance_inverse_volatility(
                db, [{"ticker": "LONGPERP"}], [{"ticker": "SHORTPERP"}],
                current, now,
            )

            self.assertFalse(success)
            self.assertTrue(status.startswith("inverse_replacement_entry_rejected:"))
            positions = paired.open_positions_for_path(db)
            self.assertEqual(len(positions), 1)
            self.assertEqual(positions[0]["ticker"], "OLDPERP")
            self.assertIsNone(db.get_meta("inverse_last_rebalance_date"))
            self.assertEqual(db.connection.execute(
                "SELECT COUNT(*) FROM inverse_trades WHERE event='CLOSE'"
            ).fetchone()[0], 0)
            diagnostic = db.connection.execute("""
                SELECT outcome,details,open_positions_before,open_positions_after
                FROM rebalance_diagnostics
                WHERE strategy_path='inverse_volatility_risk_matched'
            """).fetchone()
            self.assertEqual(diagnostic["outcome"], "replacement_entry_rejected")
            self.assertEqual(diagnostic["open_positions_before"], 1)
            self.assertEqual(diagnostic["open_positions_after"], 1)
            self.assertIn("insufficient_displayed_size", diagnostic["details"])
            db.close()

    def test_closed_held_market_blocks_inverse_rebalance_without_flattening(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "inverse-closed.sqlite3")
            paired.ensure_schema(db)
            now = datetime(2026, 12, 19, 5, 2, tzinfo=timezone.utc)
            ts = int(now.timestamp())
            self._insert_inverse_old_position(db, ts)

            long_returns = [
                0.018 * math.sin(i * 1.31) + 0.003 * math.cos(i * 0.41)
                for i in range(62)
            ]
            short_returns = [
                0.009 * math.sin(i * 0.73 + 0.8) + 0.002 * math.cos(i * 1.73)
                for i in range(62)
            ]
            db.upsert_candles("LONGPERP", candles_from_returns(long_returns), ts)
            db.upsert_candles("SHORTPERP", candles_from_returns(short_returns), ts)

            old_market = sample_market()
            old_market["schedule"] = {"is_open": False}
            current = {
                "OLDPERP": {"market": old_market, "mark": Decimal("100")},
                "LONGPERP": {"market": sample_market(), "mark": Decimal("100")},
                "SHORTPERP": {"market": sample_market(), "mark": Decimal("100")},
            }
            success, status = paired.rebalance_inverse_volatility(
                db, [{"ticker": "LONGPERP"}], [{"ticker": "SHORTPERP"}],
                current, now,
            )

            self.assertFalse(success)
            self.assertEqual(status, "inverse_existing_book_close_blocked")
            positions = paired.open_positions_for_path(db)
            self.assertEqual(len(positions), 1)
            self.assertEqual(positions[0]["ticker"], "OLDPERP")
            diagnostic = db.connection.execute("""
                SELECT outcome,details FROM rebalance_diagnostics
                WHERE strategy_path='inverse_volatility_risk_matched'
            """).fetchone()
            self.assertEqual(diagnostic["outcome"], "existing_book_close_blocked")
            self.assertIn("held_market_closed", diagnostic["details"])
            db.close()


class DailyDecisionTimingTests(unittest.TestCase):
    def test_schedule_manual_and_single_commit_trigger_gates(self):
        before = datetime(2026, 12, 9, 4, 57, tzinfo=timezone.utc)
        first_snapshot = datetime(2026, 12, 9, 5, 2, tzinfo=timezone.utc)
        late_snapshot = datetime(2026, 12, 9, 5, 7, tzinfo=timezone.utc)
        self.assertFalse(runner.scheduled_daily_decision_due(before, "schedule"))
        self.assertTrue(runner.scheduled_daily_decision_due(first_snapshot, "schedule"))
        self.assertTrue(runner.scheduled_daily_decision_due(late_snapshot, "schedule"))
        self.assertFalse(runner.scheduled_daily_decision_due(before, "workflow_dispatch"))
        self.assertTrue(runner.scheduled_daily_decision_due(first_snapshot, "workflow_dispatch"))
        self.assertFalse(runner.scheduled_daily_decision_due(first_snapshot, "push", commit_trigger=False))
        self.assertTrue(runner.scheduled_daily_decision_due(first_snapshot, "push", commit_trigger=True))
        self.assertFalse(runner.scheduled_daily_decision_due(first_snapshot, "repository_dispatch"))


if __name__ == "__main__":
    unittest.main()
