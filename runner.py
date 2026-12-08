"""Safety and methodology overlays for the core Kalshi paper engine.

The core keeps transport, persistence and report-export concerns together.
This runner adds calendar-gap normalization and stricter two-sided opening
checks before the scheduled workflow invokes the engine.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any

import sortino_paper as core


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
    if core.utc_rebalance_due(now) and db.get_meta("last_rebalance_date") != rebalance_date:
        for position in db.open_positions():
            ticker = position["ticker"]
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


def configure():
    # Refresh the daily history several times per day; data remains idempotent.
    core.HISTORY_SYNC_SECONDS = 6 * 60 * 60
    core.market_is_perpetual = market_is_perpetual
    core.daily_returns = daily_returns
    core.open_positions = open_positions
    core.sync_historical_data = sync_historical_data


configure()


if __name__ == "__main__":
    raise SystemExit(core.run_once())
