"""Safety and methodology overlays for the core Kalshi paper engine.

The core keeps transport, persistence and report-export concerns together.
This runner adds calendar-gap normalization and stricter two-sided opening
checks before the scheduled workflow invokes the engine.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from decimal import Decimal, ROUND_DOWN
from typing import Any

import sortino_paper as core
import paired_portfolios as paired


def daily_returns(candles, cutoff_ts=None):
    """Build daily-equivalent returns from consecutive observed daily closes.

    Weekends/holiday closures may create multi-day gaps for non-24/7 assets.
    Those returns are geometrically normalized over elapsed calendar days.
    Missing prices are never filled with zero; gaps over seven days are
    treated as data discontinuities and omitted.
    """
    rows = []
    for candle in candles:
        ts = core.parse_timestamp(candle.get("end_period_ts"))
        close = core.candle_close(candle)
        if ts is None or close is None or (cutoff_ts is not None and ts > cutoff_ts):
            continue
        rows.append((ts, close))
    rows.sort(key=lambda item: item[0])
    returns = []
    previous = None
    for current in rows:
        if previous is not None:
            elapsed = current[0] - previous[0]
            if 86400 <= elapsed <= 7 * 86400:
                days = elapsed / 86400.0
                ratio = float(current[1] / previous[1])
                if ratio > 0:
                    returns.append(ratio ** (1.0 / days) - 1.0)
        previous = current
    return returns


def open_positions(db, longs, shorts, current, now_ts, rebalance_date):
    """Open equal-notional long and short baskets or reject a one-sided book."""
    equity = db.cash()
    if equity <= 0 or not longs or not shorts:
        return 0

    def prepare(items, side):
        remaining = list(items)
        # Re-spread that side's 50% budget across the contracts that can meet
        # minimum size and displayed top-of-book size.
        while remaining:
            target = equity / Decimal(2) / Decimal(len(remaining))
            prepared = []
            for item in remaining:
                ticker = item["ticker"]
                market = current[ticker]["market"]
                price, source = core.position_execution_price(market, side, "open")
                if price is None or price <= 0:
                    continue
                qty = target / price
                if bool(market.get("fractional_trading_enabled", False)):
                    qty = qty.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
                else:
                    qty = qty.to_integral_value(rounding=ROUND_DOWN)
                minimum = core.positive_decimal(
                    market.get("minimum_quantity_fp", market.get("minimum_quantity"))
                ) or Decimal(0)
                if qty <= 0 or qty < minimum:
                    continue
                bid, ask, bid_size, ask_size = core.valid_quotes(market)
                displayed_size = ask_size if side == "long" else bid_size
                displayed_price = ask if side == "long" else bid
                if displayed_price is not None and displayed_size is not None and qty > displayed_size:
                    continue
                prepared.append((ticker, qty, price, source))
            if len(prepared) == len(remaining):
                return prepared
            remaining = [
                item for item in remaining
                if any(prepared_item[0] == item["ticker"] for prepared_item in prepared)
            ]
            if not remaining:
                return []
        return []

    long_prepared = prepare(longs, "long")
    short_prepared = prepare(shorts, "short")
    if not long_prepared or not short_prepared:
        return 0

    opened_by_side = {"long": 0, "short": 0}
    for side, prepared in (("long", long_prepared), ("short", short_prepared)):
        for ticker, quantity, price, source in prepared:
            cursor = db.connection.execute("""
                INSERT INTO positions(ticker,side,quantity,entry_price,entry_ts,rebalance_date,
                    is_open,funding_pnl,entry_source)
                VALUES(?,?,?,?,?,?,1,'0',?)
            """, (ticker, side, str(quantity), str(price), now_ts, rebalance_date, source))
            position_id = int(cursor.lastrowid)
            db.append_trade(
                now_ts, "OPEN", ticker, side, quantity, price, Decimal(0), position_id, source
            )
            opened_by_side[side] += 1

    # A two-sided portfolio is mandatory. perform_daily_rebalance() flattens
    # any partial opens when this returns zero.
    if not opened_by_side["long"] or not opened_by_side["short"]:
        return 0
    return opened_by_side["long"] + opened_by_side["short"]


_original_sync_historical_data = core.sync_historical_data


def sync_historical_data(client, db, perpetual_markets, now_ts):
    # Retain full daily price history for inactive perps too. New positions
    # remain restricted to active, non-halted markets in the ranking engine.
    warnings = _original_sync_historical_data(client, db, perpetual_markets, now_ts)
    now = datetime.fromtimestamp(now_ts, timezone.utc)
    rebalance_date = now.date().isoformat()
    # Before a daily reset, force a fresh funding read for every open leg so
    # settlements just before the close are not missed by the 6h throttle.
    if core.utc_rebalance_due(now) and (
        db.get_meta("last_rebalance_date") != rebalance_date
        or db.get_meta("inverse_last_rebalance_date") != rebalance_date
    ):
        # Both strategies have independent holdings but share the same funding
        # table. Refresh every distinct open ticker before either daily reset.
        positions = list(db.open_positions()) + list(paired.open_positions_for_path(db))
        refreshed_tickers: set[str] = set()
        for position in positions:
            ticker = position["ticker"]
            if ticker in refreshed_tickers:
                continue
            refreshed_tickers.add(ticker)
            try:
                rates = client.historical_funding(
                    ticker, max(core.PERPS_LAUNCH_TS, now_ts - 3 * 86400), now_ts
                )
                db.upsert_funding(ticker, rates, now_ts)
            except Exception as exc:
                warnings.append(f"pre-reset funding refresh {ticker}: {exc}")
                core.LOG.exception("Pre-reset funding refresh failed for %s", ticker)
    return warnings


def market_is_perpetual(market: dict[str, Any]) -> bool:
    """Require the exchange's perpetual-contract ticker class and no expiry.

    The current margin catalogue also includes instruments whose ticker/title
    identify finite rolling futures, but whose public response omits
    expiration_ts. A non-expiry field alone is therefore insufficient. Every
    perpetual instrument observed in the live catalogue uses the PERP suffix;
    FUTURE tickers are excluded regardless of missing expiry metadata.
    """
    ticker = str(market.get("ticker", "")).upper()
    return ticker.endswith("PERP") and market.get("expiration_ts") in (None, "")


DAILY_CLOSE_UTC = os.getenv("PAPER_DAILY_CLOSE_UTC_TIME", os.getenv("PAPER_REBALANCE_UTC_TIME", "05:00"))


def scheduled_daily_decision_due(
    now: datetime,
    event_name: str | None = None,
    commit_trigger: bool | None = None,
) -> bool:
    """Allow scheduled/manual decisions and one specifically marked commit trigger.

    Ordinary code pushes remain snapshot/report-only. The commit exception is
    explicitly enabled by the workflow only when its commit message contains
    the one-time [paper-daily-decision] marker.
    """
    event = os.getenv("GITHUB_EVENT_NAME") if event_name is None else event_name
    marked_commit = (
        os.getenv("PAPER_COMMIT_DECISION_TRIGGER", "").lower() == "true"
        if commit_trigger is None else bool(commit_trigger)
    )
    if event in (None, ""):
        allowed_event = True  # local/manual developer invocation
    elif event in ("schedule", "workflow_dispatch"):
        allowed_event = True
    elif event == "push":
        allowed_event = marked_commit
    else:
        allowed_event = False
    return allowed_event and core.utc_rebalance_due(now)


def reset_daily_decision_markers(db: core.PaperDatabase, now_ts: int,
                                 reason: str) -> dict[str, str | None]:
    """Clear only today's two rebalance guards and retain an audit of their prior values."""
    keys = {
        "equal_exposure": "last_rebalance_date",
        "inverse_volatility": "inverse_last_rebalance_date",
    }
    previous = {path: db.get_meta(key) for path, key in keys.items()}
    for path, value in previous.items():
        db.set_meta(f"decision_reset_previous_{path}_date", value or "not_set")
    db.set_meta("decision_reset_ts", now_ts)
    db.set_meta("decision_reset_reason", reason)
    db.connection.execute(
        "DELETE FROM metadata WHERE key IN (?,?)",
        (keys["equal_exposure"], keys["inverse_volatility"]),
    )
    db.connection.commit()
    return previous


def apply_one_time_commit_reset(
    db: core.PaperDatabase,
    now_ts: int,
    event_name: str | None,
    commit_trigger: bool,
    reset_requested: bool,
    trigger_sha: str | None,
) -> bool:
    """Apply a reset once per marked commit SHA; duplicate workflow reruns are safe."""
    if event_name != "push" or not commit_trigger or not reset_requested:
        return False
    sha = (trigger_sha or "").strip()
    if not sha:
        raise ValueError("A marked daily-decision commit must provide its commit SHA")
    if db.get_meta("decision_reset_trigger_sha") == sha:
        return False
    reset_daily_decision_markers(db, now_ts, "one_time_marked_commit_trigger")
    db.set_meta("decision_reset_trigger_sha", sha)
    db.set_meta("decision_reset_trigger_processed_at", now_ts)
    db.connection.commit()
    return True


def configure():
    # Daily close is a chosen UTC decision cutoff. The 5-minute cron starts at :02,
    # so its first scheduled snapshot after 05:00 UTC is normally 05:02 UTC.
    core.REBALANCE_UTC = DAILY_CLOSE_UTC
    core.HISTORY_SYNC_SECONDS = 6 * 60 * 60
    core.market_is_perpetual = market_is_perpetual
    core.daily_returns = daily_returns
    core.open_positions = open_positions
    core.sync_historical_data = sync_historical_data


configure()


def run_once() -> int:
    """Capture one shared snapshot and advance both isolated paper portfolios."""
    import logging

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    now = core.now_utc()
    now_ts = core.epoch(now)
    bucket_ts = now_ts // core.SNAPSHOT_SECONDS * core.SNAPSHOT_SECONDS
    db = core.PaperDatabase(core.DB_PATH)
    paired.ensure_schema(db)
    client = core.KalshiPerpsClient()
    warnings: list[str] = []
    try:
        all_markets = client.list_markets()
        for market in all_markets:
            db.upsert_market(market)
        perpetual_markets = [m for m in all_markets if market_is_perpetual(m)]
        active_perpetuals = [m for m in perpetual_markets if core.market_is_active(m)]
        current: dict[str, dict[str, Any]] = {}
        snapshot_mark_count = 0
        for market in perpetual_markets:
            ticker = str(market.get("ticker", ""))
            if not ticker:
                continue
            mark, source = core.mark_from_market(market, now_ts)
            current[ticker] = {"market": market, "mark": mark, "mark_source": source}
            db.record_snapshot(ticker, bucket_ts, now_ts, market, mark, source)
            if mark is not None:
                snapshot_mark_count += 1

        warnings.extend(sync_historical_data(client, db, perpetual_markets, now_ts))
        equal_funding_count = core.apply_new_funding(db)
        inverse_funding_count = paired.apply_funding(db)

        today_utc = now.astimezone(timezone.utc).date().isoformat()
        event_name = os.getenv("GITHUB_EVENT_NAME")
        is_marked_commit = (
            event_name == "push"
            and os.getenv("PAPER_COMMIT_DECISION_TRIGGER", "").lower() == "true"
        )
        reset_applied = apply_one_time_commit_reset(
            db, now_ts, event_name, is_marked_commit,
            os.getenv("PAPER_RESET_DAILY_DECISIONS", "").lower() == "true",
            os.getenv("PAPER_DAILY_DECISION_TRIGGER_SHA"),
        )
        if reset_applied:
            core.LOG.warning(
                "Cleared only the daily decision markers; historical paper state was preserved."
            )
        last_rebalance_date = db.get_meta("last_rebalance_date")
        decision_allowed = scheduled_daily_decision_due(now, event_name)
        did_rebalance = False
        if decision_allowed:
            ranked = core.build_rankings(db, active_perpetuals, now_ts)
            longs, shorts = core.choose_ranked(ranked, current)
            if last_rebalance_date != today_utc:
                did_rebalance, status = core.perform_daily_rebalance(
                    db, active_perpetuals, current, now
                )
            else:
                status = "already_rebalanced_today"
            # Retry the inverse path independently if a previous scheduled
            # attempt completed the equal path but not the parallel path.
            if db.get_meta("inverse_last_rebalance_date") != today_utc:
                inverse_success, inverse_status = paired.rebalance_inverse_volatility(
                    db, longs, shorts, current, now
                )
            else:
                inverse_success = False
                inverse_status = "inverse_already_rebalanced_today"
        elif not decision_allowed:
            status = f"daily_decision_skipped_non_decision_event:{event_name or 'unknown'}"
            inverse_status = status
        elif last_rebalance_date == today_utc:
            status = "already_rebalanced_today"
            inverse_status = (
                "inverse_already_rebalanced_today"
                if db.get_meta("inverse_last_rebalance_date") == today_utc
                else "inverse_waiting_for_next_scheduled_snapshot"
            )
        else:
            status = f"waiting_for_first_scheduled_snapshot_at_or_after_{DAILY_CLOSE_UTC}_UTC"
            inverse_status = status

        equal_equity = db.equity_mark(current)
        db.record_equity(now_ts, equal_equity)
        inverse_equity = paired.equity_mark(db, current)
        paired.record_equity(db, now_ts, inverse_equity)
        db.set_meta("last_run_ts", now_ts)
        db.set_meta("last_run_status", status)
        db.set_meta("inverse_last_run_status", inverse_status)
        db.set_meta("last_catalogue_count", len(all_markets))
        db.set_meta("last_perpetual_count", len(perpetual_markets))
        db.set_meta("last_active_perpetual_count", len(active_perpetuals))
        db.set_meta("last_snapshot_mark_count", snapshot_mark_count)
        db.set_meta("last_funding_events_applied", equal_funding_count)
        db.set_meta("inverse_last_funding_events_applied", inverse_funding_count)
        db.connection.commit()
        core.LOG.info(
            "run=%s event=%s catalogue=%d perpetual=%d active=%d marked=%d rankable=%s "
            "equal_positions=%d inverse_positions=%d equal_equity=%s inverse_equity=%s "
            "funding_equal=%d funding_inverse=%d decision=%s inverse_decision=%s",
            core.iso_utc(now_ts), event_name or "local", len(all_markets),
            len(perpetual_markets), len(active_perpetuals), snapshot_mark_count,
            db.get_meta("last_ranked_count", "n/a"), len(db.open_positions()),
            len(paired.open_positions_for_path(db)), equal_equity["equity"],
            inverse_equity["equity"], equal_funding_count, inverse_funding_count,
            status, inverse_status,
        )
        core.export_reports(
            db, now_ts, len(all_markets), len(perpetual_markets),
            len(active_perpetuals), warnings,
        )
        paired.export_reports(db, now_ts)
        return 0
    finally:
        client.close()
        db.close()



if __name__ == "__main__":
    raise SystemExit(run_once())
