import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import runner
import sortino_paper as core


class DailyDecisionResetTests(unittest.TestCase):
    def test_marked_commit_reset_is_idempotent_for_the_same_commit_sha(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "one-time.sqlite3")
            db.set_meta("last_rebalance_date", "2026-12-09")
            db.set_meta("inverse_last_rebalance_date", "2026-12-09")

            applied = runner.apply_one_time_commit_reset(
                db, 1_800_000_123, "push", True, True, "commit-sha-123"
            )
            self.assertTrue(applied)
            self.assertIsNone(db.get_meta("last_rebalance_date"))
            self.assertIsNone(db.get_meta("inverse_last_rebalance_date"))
            self.assertEqual(db.get_meta("decision_reset_trigger_sha"), "commit-sha-123")

            # Simulate the daily engine recording its successful decision.
            db.set_meta("last_rebalance_date", "2026-12-09")
            db.set_meta("inverse_last_rebalance_date", "2026-12-09")
            db.connection.commit()
            replayed = runner.apply_one_time_commit_reset(
                db, 1_800_000_456, "push", True, True, "commit-sha-123"
            )
            self.assertFalse(replayed)
            self.assertEqual(db.get_meta("last_rebalance_date"), "2026-12-09")
            self.assertEqual(db.get_meta("inverse_last_rebalance_date"), "2026-12-09")
            db.close()

    def test_reset_is_not_applied_without_the_exact_marked_push(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "unmarked.sqlite3")
            db.set_meta("last_rebalance_date", "2026-12-09")
            for event_name, commit_trigger, reset_requested in (
                ("push", False, True),
                ("push", True, False),
                ("workflow_dispatch", True, True),
                ("schedule", True, True),
            ):
                self.assertFalse(runner.apply_one_time_commit_reset(
                    db, 1_800_000_123, event_name, commit_trigger,
                    reset_requested, "commit-sha-123"
                ))
                self.assertEqual(db.get_meta("last_rebalance_date"), "2026-12-09")
            db.close()

    def test_reset_clears_only_the_two_completion_markers_and_keeps_history(self):
        with tempfile.TemporaryDirectory() as temp:
            db = core.PaperDatabase(Path(temp) / "reset.sqlite3")
            db.set_cash(Decimal("987.65"))
            db.set_meta("last_rebalance_date", "2026-12-09")
            db.set_meta("inverse_last_rebalance_date", "2026-12-09")
            db.set_meta("last_rebalance_ts", 1_800_000_000)
            db.set_meta("inverse_last_rebalance_ts", 1_800_000_001)

            db.connection.execute("""
                INSERT INTO positions(
                    ticker,side,quantity,entry_price,entry_ts,rebalance_date,
                    is_open,funding_pnl,entry_source
                ) VALUES('KEEPERPERP','long','2','100',1800000000,
                         '2026-12-09',1,'0','reset-test')
            """)
            db.append_trade(
                1_800_000_000, "OPEN", "KEEPERPERP", "long",
                Decimal("2"), Decimal("100"), Decimal(0), 1, "preserve this trade",
            )
            db.record_equity(1_800_000_000, {
                "cash": Decimal("987.65"),
                "unrealized": Decimal("3.25"),
                "equity": Decimal("990.90"),
                "long_exposure": Decimal("200"),
                "short_exposure": Decimal("0"),
                "net_exposure": Decimal("200"),
            })
            db.connection.commit()

            previous = runner.reset_daily_decision_markers(
                db, 1_800_000_123, "test_one_time_reset"
            )

            self.assertEqual(previous, {
                "equal_exposure": "2026-12-09",
                "inverse_volatility": "2026-12-09",
            })
            self.assertIsNone(db.get_meta("last_rebalance_date"))
            self.assertIsNone(db.get_meta("inverse_last_rebalance_date"))
            self.assertEqual(db.get_meta("last_rebalance_ts"), "1800000000")
            self.assertEqual(db.get_meta("inverse_last_rebalance_ts"), "1800000001")
            self.assertEqual(db.get_meta("decision_reset_previous_equal_exposure_date"), "2026-12-09")
            self.assertEqual(db.get_meta("decision_reset_previous_inverse_volatility_date"), "2026-12-09")
            self.assertEqual(db.get_meta("decision_reset_ts"), "1800000123")
            self.assertEqual(db.get_meta("decision_reset_reason"), "test_one_time_reset")
            self.assertEqual(db.cash(), Decimal("987.65"))
            self.assertEqual(len(db.open_positions()), 1)
            self.assertEqual(db.connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 1)
            self.assertEqual(db.connection.execute("SELECT COUNT(*) FROM equity_curve").fetchone()[0], 1)
            db.close()


if __name__ == "__main__":
    unittest.main()
