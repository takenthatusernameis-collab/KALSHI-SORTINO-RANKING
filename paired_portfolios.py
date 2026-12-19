"""Independent inverse-volatility paper path paired with the equal-exposure engine.

Both paths share one market-data/ranking database but maintain isolated cash,
positions, funding application, trades and equity observations.
"""
from __future__ import annotations

import csv
import html
import json
import math
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any, Iterable, Mapping

import sortino_paper as core

UTC = timezone.utc
REPORTS_DIR = Path("reports")
LOOKBACK_OBSERVATIONS = 62
MIN_COMMON_OBSERVATIONS = 30
MAX_LEVERAGE = Decimal("5")


def ensure_schema(db: core.PaperDatabase) -> None:
    db.connection.executescript("""
    CREATE TABLE IF NOT EXISTS inverse_positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker TEXT NOT NULL, side TEXT NOT NULL, quantity TEXT NOT NULL,
        entry_price TEXT NOT NULL, entry_ts INTEGER NOT NULL,
        rebalance_date TEXT NOT NULL, is_open INTEGER NOT NULL DEFAULT 1,
        exit_price TEXT, exit_ts INTEGER, realized_price_pnl TEXT,
        funding_pnl TEXT NOT NULL DEFAULT '0', entry_source TEXT NOT NULL,
        exit_source TEXT, target_notional TEXT NOT NULL, leverage TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_inverse_positions_open
        ON inverse_positions(is_open,ticker);
    CREATE TABLE IF NOT EXISTS inverse_trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT, event_ts INTEGER NOT NULL,
        event TEXT NOT NULL, ticker TEXT NOT NULL, side TEXT NOT NULL,
        quantity TEXT NOT NULL, price TEXT, notional TEXT, pnl TEXT,
        position_id INTEGER, note TEXT
    );
    CREATE TABLE IF NOT EXISTS inverse_funding_applied (
        position_id INTEGER NOT NULL, funding_ts INTEGER NOT NULL, amount TEXT NOT NULL,
        PRIMARY KEY(position_id,funding_ts)
    );
    CREATE TABLE IF NOT EXISTS inverse_equity_curve (
        snapshot_ts INTEGER PRIMARY KEY, cash TEXT NOT NULL,
        unrealized_pnl TEXT NOT NULL, equity TEXT NOT NULL,
        long_exposure TEXT NOT NULL, short_exposure TEXT NOT NULL,
        net_exposure TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS inverse_allocations (
        rebalance_date TEXT PRIMARY KEY, long_ticker TEXT NOT NULL,
        short_ticker TEXT NOT NULL, long_volatility REAL NOT NULL,
        short_volatility REAL NOT NULL, long_weight REAL NOT NULL,
        short_weight REAL NOT NULL, raw_leverage REAL NOT NULL,
        leverage_used REAL NOT NULL, target_daily_volatility REAL NOT NULL,
        estimated_daily_volatility REAL NOT NULL,
        common_observations INTEGER NOT NULL, leverage_capped INTEGER NOT NULL
    );
    """)
    db.connection.commit()


def daily_return_map(candles: Iterable[dict[str, Any]],
                     cutoff_ts: int | None = None) -> dict[int, float]:
    """Return timestamp-keyed daily-equivalent returns, without filling gaps."""
    rows: list[tuple[int, Decimal]] = []
    for candle in candles:
        ts = core.parse_timestamp(candle.get("end_period_ts"))
        close = core.candle_close(candle)
        if ts is None or close is None or (cutoff_ts is not None and ts > cutoff_ts):
            continue
        rows.append((ts, close))
    rows.sort(key=lambda item: item[0])
    result: dict[int, float] = {}
    previous: tuple[int, Decimal] | None = None
    for current in rows:
        if previous is not None:
            elapsed = current[0] - previous[0]
            if 86400 <= elapsed <= 7 * 86400:
                days = elapsed / 86400.0
                ratio = float(current[1] / previous[1])
                if ratio > 0 and math.isfinite(ratio):
                    result[current[0]] = ratio ** (1.0 / days) - 1.0
        previous = current
    return result


def _sample_volatility(values: Iterable[float]) -> float | None:
    clean = [float(value) for value in values if math.isfinite(float(value))]
    if len(clean) < 2:
        return None
    mean = sum(clean) / len(clean)
    variance = sum((value - mean) ** 2 for value in clean) / (len(clean) - 1)
    result = math.sqrt(max(variance, 0.0))
    return result if math.isfinite(result) else None


def estimate_inverse_volatility_allocation(
    long_returns: Mapping[int, float],
    short_returns: Mapping[int, float],
    lookback: int = LOOKBACK_OBSERVATIONS,
    min_common: int = MIN_COMMON_OBSERVATIONS,
    max_leverage: float = float(MAX_LEVERAGE),
) -> dict[str, float | int | bool] | None:
    """Inverse-vol weights, then scale gross leverage to equal-weight pair risk.

    Weights are proportional to 1 / each leg's realized volatility. Risk is
    measured on aligned long-minus-short daily portfolio returns, using the
    latest lookback common observations. The leverage cap is an operational
    guardrail; when reached, exact target-risk matching is not claimed.
    """
    if lookback < 2 or min_common < 2 or max_leverage <= 0:
        raise ValueError("lookback, min_common and max_leverage must be positive")
    common = sorted(set(long_returns).intersection(short_returns))[-lookback:]
    if len(common) < min_common:
        return None
    long_values = [float(long_returns[ts]) for ts in common]
    short_values = [float(short_returns[ts]) for ts in common]
    if not all(math.isfinite(x) for x in long_values + short_values):
        return None
    long_vol = _sample_volatility(long_values)
    short_vol = _sample_volatility(short_values)
    if long_vol is None or short_vol is None or long_vol <= 0 or short_vol <= 0:
        return None

    inv_long = 1.0 / long_vol
    inv_short = 1.0 / short_vol
    weight_total = inv_long + inv_short
    long_weight = inv_long / weight_total
    short_weight = inv_short / weight_total

    equal_returns = [
        0.5 * long_ret - 0.5 * short_ret
        for long_ret, short_ret in zip(long_values, short_values)
    ]
    inverse_returns = [
        long_weight * long_ret - short_weight * short_ret
        for long_ret, short_ret in zip(long_values, short_values)
    ]
    target_vol = _sample_volatility(equal_returns)
    unlevered_inverse_vol = _sample_volatility(inverse_returns)
    if (target_vol is None or unlevered_inverse_vol is None
            or target_vol <= 0 or unlevered_inverse_vol <= 0):
        return None
    raw_leverage = target_vol / unlevered_inverse_vol
    if not math.isfinite(raw_leverage) or raw_leverage <= 0:
        return None
    leverage_used = min(raw_leverage, max_leverage)
    return {
        "long_volatility": long_vol,
        "short_volatility": short_vol,
        "long_weight": long_weight,
        "short_weight": short_weight,
        "raw_leverage": raw_leverage,
        "leverage_used": leverage_used,
        "target_daily_volatility": target_vol,
        "estimated_daily_volatility": unlevered_inverse_vol * leverage_used,
        "common_observations": len(common),
        "leverage_capped": raw_leverage > max_leverage,
    }


def allocation_for_pair(db: core.PaperDatabase, long_ticker: str,
                        short_ticker: str, cutoff_ts: int) -> dict[str, float | int | bool] | None:
    long_map = daily_return_map(db.candles(long_ticker), cutoff_ts)
    short_map = daily_return_map(db.candles(short_ticker), cutoff_ts)
    return estimate_inverse_volatility_allocation(long_map, short_map)


def _inverse_cash(db: core.PaperDatabase) -> Decimal:
    value = db.get_meta("inverse_cash_usd")
    if value is None:
        initial = Decimal(db.get_meta("initial_equity_usd", str(core.INITIAL_EQUITY)))
        db.set_meta("inverse_cash_usd", initial)
        db.set_meta("inverse_initial_equity_usd", initial)
        # Preserve any enclosing rebalance savepoint; outer runner/db.close commits.
        return initial
    return Decimal(value)


def _set_inverse_cash(db: core.PaperDatabase, value: Decimal) -> None:
    db.set_meta("inverse_cash_usd", value)


def _append_trade(db: core.PaperDatabase, event_ts: int, event: str,
                  ticker: str, side: str, quantity: Decimal,
                  price: Decimal | None, pnl: Decimal | None,
                  position_id: int | None, note: str = "") -> None:
    notional = abs(quantity * price) if price is not None else None
    db.connection.execute("""
        INSERT INTO inverse_trades(event_ts,event,ticker,side,quantity,price,notional,pnl,position_id,note)
        VALUES(?,?,?,?,?,?,?,?,?,?)
    """, (
        event_ts, event, ticker, side, str(quantity),
        str(price) if price is not None else None,
        str(notional) if notional is not None else None,
        str(pnl) if pnl is not None else None, position_id, note,
    ))


def open_positions(db: core.PaperDatabase, longs: list[dict[str, Any]],
                   shorts: list[dict[str, Any]], current: dict[str, dict[str, Any]],
                   now_ts: int, rebalance_date: str,
                   allocation: Mapping[str, float | int | bool]) -> int:
    diagnostic: dict[str, Any] = {
        "selected_long": [item.get("ticker", "") for item in longs],
        "selected_short": [item.get("ticker", "") for item in shorts],
        "rejections": [], "warnings": [],
    }
    if len(longs) != 1 or len(shorts) != 1:
        diagnostic["rejections"].append("exactly_one_long_and_one_short_required")
        db.set_meta("inverse_entry_diagnostic_json", json.dumps(diagnostic, sort_keys=True))
        return 0
    equity = _inverse_cash(db)
    if equity <= 0:
        diagnostic["rejections"].append("non_positive_equity")
        db.set_meta("inverse_entry_diagnostic_json", json.dumps(diagnostic, sort_keys=True))
        return 0
    leverage = Decimal(str(allocation["leverage_used"]))
    long_weight = Decimal(str(allocation["long_weight"]))
    short_weight = Decimal(str(allocation["short_weight"]))
    gross_notional = equity * leverage
    targets = (
        (str(longs[0]["ticker"]), "long", gross_notional * long_weight),
        (str(shorts[0]["ticker"]), "short", gross_notional * short_weight),
    )
    prepared: list[dict[str, Any]] = []
    for ticker, side, target_notional in targets:
        order, reason = core.prepare_entry_order(
            ticker, side, target_notional, current, now_ts
        )
        if reason:
            diagnostic["rejections"].append({
                "ticker": ticker, "side": side, "reason": reason,
            })
        elif order is not None:
            prepared.append(order)
            if order["warning"]:
                diagnostic["warnings"].append({
                    "ticker": ticker, "side": side, "warning": order["warning"],
                })
    if diagnostic["rejections"] or len(prepared) != 2:
        db.set_meta("inverse_entry_diagnostic_json", json.dumps(diagnostic, sort_keys=True))
        return 0

    for order in prepared:
        cursor = db.connection.execute("""
            INSERT INTO inverse_positions(
                ticker,side,quantity,entry_price,entry_ts,rebalance_date,is_open,
                funding_pnl,entry_source,target_notional,leverage
            ) VALUES(?,?,?,?,?,?,1,'0',?,?,?)
        """, (
            order["ticker"], order["side"], str(order["quantity"]), str(order["price"]),
            now_ts, rebalance_date, order["source"], str(order["target_notional"]),
            str(leverage),
        ))
        position_id = int(cursor.lastrowid)
        _append_trade(
            db, now_ts, "OPEN", order["ticker"], order["side"], order["quantity"],
            order["price"], Decimal(0), position_id,
            f"inverse-volatility risk-matched path; leverage={leverage}",
        )
    diagnostic["opened_positions"] = len(prepared)
    db.set_meta("inverse_entry_diagnostic_json", json.dumps(diagnostic, sort_keys=True))
    return len(prepared)


def open_positions_for_path(db: core.PaperDatabase) -> list[sqlite3.Row]:
    return list(db.connection.execute(
        "SELECT * FROM inverse_positions WHERE is_open=1 ORDER BY ticker"
    ))


def close_all_positions(db: core.PaperDatabase,
                        current: dict[str, dict[str, Any]], now_ts: int) -> bool:
    positions = open_positions_for_path(db)
    cash = _inverse_cash(db)
    closing: list[tuple[sqlite3.Row, Decimal, str, Decimal]] = []
    for position in positions:
        ticker = str(position["ticker"])
        info = current.get(ticker, {})
        market = info.get("market")
        if market is None:
            snap = db.latest_snapshot(ticker)
            if (not snap or snap["mark_price"] is None
                    or now_ts - int(snap["snapshot_ts"]) > core.MARK_MAX_AGE_SECONDS):
                db.set_meta("inverse_close_diagnostic_json", json.dumps({
                    "ticker": ticker, "reason": "missing_or_stale_exit_snapshot"
                }, sort_keys=True))
                return False
            market = {
                "status": snap["status"],
                "schedule": {"is_open": bool(snap["market_open"])},
                "bid": snap["bid"], "ask": snap["ask"],
                "bid_size_fp": snap["bid_size"], "ask_size_fp": snap["ask_size"],
                "liquidation_mark_price": {
                    "price": snap["mark_price"], "ts_ms": int(snap["snapshot_ts"]) * 1000,
                },
            }
        if not core.market_is_active(market):
            db.set_meta("inverse_close_diagnostic_json", json.dumps({
                "ticker": ticker, "reason": "held_market_inactive_or_halted"
            }, sort_keys=True))
            return False
        if not core.market_is_open_now(market):
            db.set_meta("inverse_close_diagnostic_json", json.dumps({
                "ticker": ticker, "reason": "held_market_closed"
            }, sort_keys=True))
            return False
        price, source = core.position_execution_price(
            market, position["side"], "close", at_ts=now_ts
        )
        if (price is None or price <= 0
                or source.startswith("mark_fallback:market_not_open_or_active")):
            db.set_meta("inverse_close_diagnostic_json", json.dumps({
                "ticker": ticker, "reason": "missing_valid_exit_price", "source": source
            }, sort_keys=True))
            return False
        quantity = Decimal(position["quantity"])
        sign = Decimal(1) if position["side"] == "long" else Decimal(-1)
        pnl = sign * quantity * (price - Decimal(position["entry_price"]))
        closing.append((position, price, source, pnl))
    for position, price, source, pnl in closing:
        cash += pnl
        db.connection.execute("""
            UPDATE inverse_positions
            SET is_open=0,exit_price=?,exit_ts=?,realized_price_pnl=?,exit_source=?
            WHERE id=?
        """, (str(price), now_ts, str(pnl), source, position["id"]))
        _append_trade(
            db, now_ts, "CLOSE", position["ticker"], position["side"],
            Decimal(position["quantity"]), price, pnl, int(position["id"]), source,
        )
    _set_inverse_cash(db, cash)
    db.set_meta("inverse_close_diagnostic_json", json.dumps({"result": "all_held_positions_closable"}))
    return True


def apply_funding(db: core.PaperDatabase) -> int:
    cash = _inverse_cash(db)
    applied = 0
    for position in open_positions_for_path(db):
        position_id = int(position["id"])
        side_sign = Decimal(1) if position["side"] == "long" else Decimal(-1)
        quantity = Decimal(position["quantity"])
        for rate in db.funding_for_ticker(position["ticker"], int(position["entry_ts"])):
            funding_ts = int(rate["funding_ts"])
            amount = (
                -side_sign * quantity * Decimal(rate["mark_price"]) * Decimal(rate["funding_rate"])
            )
            cursor = db.connection.execute("""
                INSERT OR IGNORE INTO inverse_funding_applied(position_id,funding_ts,amount)
                VALUES(?,?,?)
            """, (position_id, funding_ts, str(amount)))
            if cursor.rowcount:
                cash += amount
                previous = db.connection.execute(
                    "SELECT funding_pnl FROM inverse_positions WHERE id=?", (position_id,)
                ).fetchone()
                db.connection.execute(
                    "UPDATE inverse_positions SET funding_pnl=? WHERE id=?",
                    (str(Decimal(previous["funding_pnl"]) + amount), position_id),
                )
                _append_trade(
                    db, funding_ts, "FUNDING", position["ticker"], position["side"],
                    quantity, Decimal(rate["mark_price"]), amount, position_id,
                    "Settled Kalshi funding; positive funding is paid by longs and received by shorts",
                )
                applied += 1
    _set_inverse_cash(db, cash)
    return applied


def equity_mark(db: core.PaperDatabase,
                current: dict[str, dict[str, Any]]) -> dict[str, Decimal]:
    cash = _inverse_cash(db)
    unrealized = Decimal(0)
    long_exposure = Decimal(0)
    short_exposure = Decimal(0)
    for position in open_positions_for_path(db):
        info = current.get(position["ticker"], {})
        mark = info.get("mark")
        if mark is None:
            snap = db.latest_snapshot(position["ticker"])
            if snap and snap["mark_price"] is not None:
                mark = Decimal(snap["mark_price"])
        if mark is None:
            continue
        quantity = Decimal(position["quantity"])
        entry = Decimal(position["entry_price"])
        sign = Decimal(1) if position["side"] == "long" else Decimal(-1)
        unrealized += sign * quantity * (mark - entry)
        exposure = abs(quantity * mark)
        if position["side"] == "long":
            long_exposure += exposure
        else:
            short_exposure += exposure
    return {
        "cash": cash, "unrealized": unrealized, "equity": cash + unrealized,
        "long_exposure": long_exposure, "short_exposure": short_exposure,
        "net_exposure": long_exposure - short_exposure,
    }


def record_equity(db: core.PaperDatabase, timestamp: int,
                  values: Mapping[str, Decimal]) -> None:
    db.connection.execute("""
        INSERT OR REPLACE INTO inverse_equity_curve(
            snapshot_ts,cash,unrealized_pnl,equity,long_exposure,short_exposure,net_exposure
        ) VALUES(?,?,?,?,?,?,?)
    """, (
        timestamp, str(values["cash"]), str(values["unrealized"]), str(values["equity"]),
        str(values["long_exposure"]), str(values["short_exposure"]), str(values["net_exposure"]),
    ))


def rebalance_inverse_volatility(
    db: core.PaperDatabase,
    longs: list[dict[str, Any]],
    shorts: list[dict[str, Any]],
    current: dict[str, dict[str, Any]],
    now: datetime,
) -> tuple[bool, str]:
    ensure_schema(db)
    now_utc = now.astimezone(UTC)
    rebalance_date = now_utc.date().isoformat()
    if db.get_meta("inverse_last_rebalance_date") == rebalance_date:
        return False, "inverse_already_rebalanced_today"
    now_ts = core.epoch(now_utc)
    positions_before = len(open_positions_for_path(db))
    selected_long = ",".join(str(item["ticker"]) for item in longs)
    selected_short = ",".join(str(item["ticker"]) for item in shorts)

    if len(longs) != 1 or len(shorts) != 1:
        details = {
            "reason": "exactly_one_long_and_one_short_required",
            "selected_long": selected_long, "selected_short": selected_short,
        }
        db.set_meta("inverse_last_status", "inverse_no_eligible_long_short_pair")
        core.record_rebalance_diagnostic(
            db, "inverse_volatility_risk_matched", now_ts, rebalance_date,
            selected_long, selected_short, "no_eligible_pair", details,
            positions_before, positions_before,
        )
        return False, "inverse_no_eligible_long_short_pair"

    long_ticker = str(longs[0]["ticker"])
    short_ticker = str(shorts[0]["ticker"])
    allocation = allocation_for_pair(db, long_ticker, short_ticker, now_ts)
    if allocation is None:
        details = {
            "reason": "insufficient_aligned_history_or_undefined_pair_volatility",
            "long_ticker": long_ticker, "short_ticker": short_ticker,
        }
        db.set_meta("inverse_last_status", "inverse_risk_estimate_unavailable")
        core.record_rebalance_diagnostic(
            db, "inverse_volatility_risk_matched", now_ts, rebalance_date,
            selected_long, selected_short, "risk_estimate_unavailable", details,
            positions_before, positions_before,
        )
        return False, "inverse_risk_estimate_unavailable"

    savepoint = "inverse_volatility_rebalance"
    db.connection.execute(f"SAVEPOINT {savepoint}")
    savepoint_active = True
    try:
        if not close_all_positions(db, current, now_ts):
            close_detail = db.get_meta("inverse_close_diagnostic_json", "close_validation_failed")
            db.connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            savepoint_active = False
            db.set_meta("inverse_last_status", "inverse_existing_book_close_blocked")
            core.record_rebalance_diagnostic(
                db, "inverse_volatility_risk_matched", now_ts, rebalance_date,
                selected_long, selected_short, "existing_book_close_blocked",
                close_detail, positions_before, len(open_positions_for_path(db)),
            )
            return False, "inverse_existing_book_close_blocked"

        opened = open_positions(
            db, longs, shorts, current, now_ts, rebalance_date, allocation
        )
        entry_detail = db.get_meta("inverse_entry_diagnostic_json", "{}")
        if opened != 2:
            db.connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            savepoint_active = False
            db.set_meta("inverse_last_status", f"inverse_replacement_entry_rejected:{opened}/2")
            core.record_rebalance_diagnostic(
                db, "inverse_volatility_risk_matched", now_ts, rebalance_date,
                selected_long, selected_short, "replacement_entry_rejected",
                entry_detail, positions_before, len(open_positions_for_path(db)),
            )
            return False, f"inverse_replacement_entry_rejected:{opened}/2"

        db.connection.execute("""
            INSERT OR REPLACE INTO inverse_allocations(
                rebalance_date,long_ticker,short_ticker,long_volatility,short_volatility,
                long_weight,short_weight,raw_leverage,leverage_used,target_daily_volatility,
                estimated_daily_volatility,common_observations,leverage_capped
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            rebalance_date, long_ticker, short_ticker,
            float(allocation["long_volatility"]), float(allocation["short_volatility"]),
            float(allocation["long_weight"]), float(allocation["short_weight"]),
            float(allocation["raw_leverage"]), float(allocation["leverage_used"]),
            float(allocation["target_daily_volatility"]),
            float(allocation["estimated_daily_volatility"]),
            int(allocation["common_observations"]), int(bool(allocation["leverage_capped"])),
        ))
        db.set_meta("inverse_last_rebalance_date", rebalance_date)
        db.set_meta("inverse_last_rebalance_ts", now_ts)
        db.set_meta("inverse_last_long", long_ticker)
        db.set_meta("inverse_last_short", short_ticker)
        db.set_meta("inverse_last_status", "success_opened_two_positions")
        suffix = "_leverage_capped" if allocation["leverage_capped"] else ""
        success_status = (
            f"inverse_success_opened:2;leverage={float(allocation['leverage_used']):.4f}"
            f"{suffix};common_returns={allocation['common_observations']}"
        )
        core.record_rebalance_diagnostic(
            db, "inverse_volatility_risk_matched", now_ts, rebalance_date,
            selected_long, selected_short, "success", {
                "opened_positions": opened, "entry_validation": entry_detail,
                "leverage_used": float(allocation["leverage_used"]),
                "common_return_observations": int(allocation["common_observations"]),
            }, positions_before, len(open_positions_for_path(db)),
        )
        db.connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        savepoint_active = False
        return True, success_status
    except Exception as exc:
        if savepoint_active:
            db.connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            savepoint_active = False
        db.set_meta("inverse_last_status", "inverse_internal_error")
        core.record_rebalance_diagnostic(
            db, "inverse_volatility_risk_matched", now_ts, rebalance_date,
            selected_long, selected_short, "internal_error", {
                "exception_type": type(exc).__name__, "message": str(exc),
            }, positions_before, len(open_positions_for_path(db)),
        )
        raise


def _rows(db: core.PaperDatabase, query: str) -> list[sqlite3.Row]:
    return list(db.connection.execute(query))


def _fmt(value: Any) -> str:
    return "" if value is None else str(value)


def build_combined_ledger_rows(db: core.PaperDatabase) -> list[list[str]]:
    """One timestamp-sorted event stream: both paths' equity marks and trades."""
    rows: list[tuple[int, list[str]]] = []
    for r in _rows(db, "SELECT * FROM equity_curve ORDER BY snapshot_ts"):
        ts = int(r["snapshot_ts"])
        rows.append((ts, [
            core.iso_utc(ts), "EQUITY", "equal_exposure", "", "", "", "",
            "", _fmt(r["cash"]), _fmt(r["unrealized_pnl"]), _fmt(r["equity"]),
            _fmt(r["long_exposure"]), _fmt(r["short_exposure"]), _fmt(r["net_exposure"]),
            "", "", "five_minute_snapshot",
        ]))
    for r in _rows(db, "SELECT * FROM inverse_equity_curve ORDER BY snapshot_ts"):
        ts = int(r["snapshot_ts"])
        rows.append((ts, [
            core.iso_utc(ts), "EQUITY", "inverse_volatility_risk_matched", "", "", "", "",
            "", _fmt(r["cash"]), _fmt(r["unrealized_pnl"]), _fmt(r["equity"]),
            _fmt(r["long_exposure"]), _fmt(r["short_exposure"]), _fmt(r["net_exposure"]),
            "", "", "five_minute_snapshot",
        ]))
    for r in _rows(db, "SELECT * FROM trades ORDER BY event_ts,id"):
        ts = int(r["event_ts"])
        rows.append((ts, [
            core.iso_utc(ts), _fmt(r["event"]), "equal_exposure", _fmt(r["ticker"]),
            _fmt(r["side"]), _fmt(r["quantity"]), _fmt(r["price"]), _fmt(r["notional"]),
            "", "", "", "", "", "", _fmt(r["pnl"]), _fmt(r["position_id"]), _fmt(r["note"]),
        ]))
    for r in _rows(db, "SELECT * FROM inverse_trades ORDER BY event_ts,id"):
        ts = int(r["event_ts"])
        rows.append((ts, [
            core.iso_utc(ts), _fmt(r["event"]), "inverse_volatility_risk_matched",
            _fmt(r["ticker"]), _fmt(r["side"]), _fmt(r["quantity"]), _fmt(r["price"]),
            _fmt(r["notional"]), "", "", "", "", "", "", _fmt(r["pnl"]),
            _fmt(r["position_id"]), _fmt(r["note"]),
        ]))
    rows.sort(key=lambda item: (item[0], item[1][2], item[1][1], item[1][15]))
    return [item[1] for item in rows]


def render_paired_equity_curve_svg(
    equal_rows: list[sqlite3.Row],
    inverse_rows: list[sqlite3.Row],
    initial_equity: Decimal,
) -> str:
    equal = [(int(r["snapshot_ts"]), float(Decimal(r["equity"]))) for r in equal_rows]
    inverse = [(int(r["snapshot_ts"]), float(Decimal(r["equity"]))) for r in inverse_rows]
    all_points = equal + inverse
    if not all_points:
        return ('<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="320" '
                'viewBox="0 0 1200 320"><text x="600" y="160" text-anchor="middle" '
                'font-family="Arial,sans-serif" font-size="24">Waiting for portfolio equity observations</text></svg>')
    left, right, top, bottom = 112.0, 1145.0, 98.0, 390.0
    values = [value for _, value in all_points] + [float(initial_equity)]
    low, high = min(values), max(values)
    span = max(high - low, abs(high) * 0.02, 0.01)
    low -= span * 0.12
    high += span * 0.12
    min_ts = min(ts for ts, _ in all_points)
    max_ts = max(ts for ts, _ in all_points)

    def x_at(ts: int) -> float:
        if max_ts == min_ts:
            return (left + right) / 2
        return left + (right - left) * (ts - min_ts) / (max_ts - min_ts)

    def y_at(value: float) -> float:
        return bottom - (value - low) / (high - low) * (bottom - top)

    pieces = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="480" '
        'viewBox="0 0 1200 480" role="img" aria-labelledby="chart-title chart-desc">',
        '<title id="chart-title">Kalshi Sortino — Equal Exposure vs Inverse Volatility Equity</title>',
        f'<desc id="chart-desc">Equal exposure path has {len(equal)} observations; inverse-volatility '
        f'risk-matched path has {len(inverse)} observations.</desc>',
        '<rect width="100%" height="100%" fill="#fff"/>',
        '<g font-family="Arial,sans-serif" fill="#222">',
        '<text x="600" y="34" font-size="24" font-weight="bold" text-anchor="middle">'
        'Kalshi Sortino Paper Portfolios — Equity Comparison</text>',
        '<text x="600" y="62" font-size="15" fill="#666" text-anchor="middle">'
        '62-return Sortino gate · one long / one short · risk-matched paths · paper only</text>',
    ]
    for i in range(5):
        frac = i / 4
        value = high - (high - low) * frac
        y = top + (bottom - top) * frac
        pieces.extend([
            f'<line x1="{left:.0f}" y1="{y:.2f}" x2="{right:.0f}" y2="{y:.2f}" stroke="#e5e7eb"/>',
            f'<text x="{left-12:.0f}" y="{y+5:.2f}" text-anchor="end" font-size="14" fill="#555">{value:,.2f} USD</text>',
        ])
    initial_y = y_at(float(initial_equity))
    pieces.extend([
        f'<line x1="{left:.0f}" y1="{initial_y:.2f}" x2="{right:.0f}" y2="{initial_y:.2f}" '
        'stroke="#777" stroke-width="1.5" stroke-dasharray="6 5"/>',
        f'<text x="{right-8:.0f}" y="{initial_y-8:.2f}" text-anchor="end" font-size="13" fill="#555">'
        f'Initial capital: {initial_equity:.2f} USD</text>',
        f'<line x1="{left:.0f}" y1="{top:.0f}" x2="{left:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
        f'<line x1="{left:.0f}" y1="{bottom:.0f}" x2="{right:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
    ])
    for points, stroke, label in (
        (equal, "#2563eb", "Equal exposure"),
        (inverse, "#059669", "Inverse volatility, risk-matched"),
    ):
        if points:
            coords = " ".join(f"{x_at(ts):.2f},{y_at(value):.2f}" for ts, value in points)
            if len(points) > 1:
                pieces.append(
                    f'<polyline points="{coords}" fill="none" stroke="{stroke}" stroke-width="3" '
                    'stroke-linecap="round" stroke-linejoin="round"/>'
                )
            else:
                x, y = x_at(points[0][0]), y_at(points[0][1])
                pieces.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="5" fill="{stroke}"/>')
            x, y = x_at(points[-1][0]), y_at(points[-1][1])
            pieces.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4.5" fill="{stroke}"/>')
            legend_x = 130 if label == "Equal exposure" else 330
            pieces.append(f'<line x1="{legend_x}" y1="82" x2="{legend_x+30}" y2="82" stroke="{stroke}" stroke-width="3"/>')
            pieces.append(f'<text x="{legend_x+38}" y="87" font-size="14" fill="#444">{label}</text>')
            latest_value = points[-1][1]
            pieces.append(
                f'<text x="{right-8:.0f}" y="{y-10:.2f}" text-anchor="end" font-size="13" '
                f'fill="{stroke}">{latest_value:,.4f} USD</text>'
            )
    for ts, anchor, x in (
        (min_ts, "start", left),
        ((min_ts + max_ts) // 2, "middle", (left + right) / 2),
        (max_ts, "end", right),
    ):
        date_label = datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")
        time_label = datetime.fromtimestamp(ts, UTC).strftime("%H:%M UTC")
        pieces.append(
            f'<text x="{x:.2f}" y="432" text-anchor="{anchor}" font-size="15" '
            f'font-weight="bold" fill="#444">{date_label}</text>'
        )
        pieces.append(
            f'<text x="{x:.2f}" y="454" text-anchor="{anchor}" font-size="13" '
            f'fill="#555">{time_label}</text>'
        )
    pieces.extend([
        f'<text x="{right:.0f}" y="475" text-anchor="end" font-size="12" fill="#777">'
        f'equal observations: {len(equal)} · inverse-vol observations: {len(inverse)} · USD</text>',
        '</g></svg>',
    ])
    return "".join(pieces)


def render_inverse_volatility_equity_curve_svg(
    rows: list[sqlite3.Row],
    initial_equity: Decimal,
    allocation: sqlite3.Row | None = None,
) -> str:
    """Render only observed inverse-volatility path equity; never backfill pre-activation."""
    points = [
        (int(row["snapshot_ts"]), float(Decimal(row["equity"])))
        for row in rows
    ]
    title = "Kalshi Sortino — Inverse-Volatility Risk-Matched Equity"
    if not points:
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="320" '
            'viewBox="0 0 1200 320" role="img"><text x="600" y="160" '
            'text-anchor="middle" font-family="Arial,sans-serif" font-size="24">'
            'Waiting for inverse-volatility equity observations</text></svg>'
        )

    left, right, top, bottom = 112.0, 1145.0, 112.0, 390.0
    values = [value for _, value in points] + [float(initial_equity)]
    low, high = min(values), max(values)
    span = max(high - low, abs(high) * 0.002, 0.01)
    low -= span * 0.12
    high += span * 0.12
    min_ts, max_ts = points[0][0], points[-1][0]

    def x_at(ts: int) -> float:
        if max_ts == min_ts:
            return (left + right) / 2
        return left + (right - left) * (ts - min_ts) / (max_ts - min_ts)

    def y_at(value: float) -> float:
        return bottom - (value - low) / (high - low) * (bottom - top)

    if allocation is not None:
        leverage = float(allocation["leverage_used"])
        target_risk = float(allocation["target_daily_volatility"])
        estimated_risk = float(allocation["estimated_daily_volatility"])
        cap_note = " · leverage cap hit" if bool(allocation["leverage_capped"]) else ""
        subtitle = (
            f"Inverse-volatility weights · leverage {leverage:.4f}x · "
            f"equal-exposure target risk {target_risk:.4%} daily · "
            f"estimated risk after leverage {estimated_risk:.4%}{cap_note}"
        )
        leverage_note = f"{leverage:.4f}x leverage"
    else:
        subtitle = "Independent inverse-volatility paper path · no pre-activation values fabricated"
        leverage_note = "risk-matched leverage unavailable"

    pieces = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="480" '
        'viewBox="0 0 1200 480" role="img" aria-labelledby="inverse-equity-title inverse-equity-desc">',
        f'<title id="inverse-equity-title">{title}</title>',
        f'<desc id="inverse-equity-desc">Inverse-volatility risk-matched equity path; {len(points)} '
        'recorded observations, beginning at path activation. No earlier values are fabricated.</desc>',
        '<rect width="100%" height="100%" fill="#fff"/>',
        '<g font-family="Arial,sans-serif" fill="#222">',
        f'<text x="600" y="34" font-size="24" font-weight="bold" text-anchor="middle">{title}</text>',
        f'<text x="600" y="66" font-size="14" fill="#666" text-anchor="middle">{subtitle}</text>',
    ]
    for i in range(5):
        frac = i / 4
        value = high - (high - low) * frac
        y = top + (bottom - top) * frac
        pieces.extend([
            f'<line x1="{left:.0f}" y1="{y:.2f}" x2="{right:.0f}" y2="{y:.2f}" stroke="#e5e7eb"/>',
            f'<text x="{left-12:.0f}" y="{y+5:.2f}" text-anchor="end" font-size="14" fill="#555">{value:,.2f} USD</text>',
        ])

    initial_y = y_at(float(initial_equity))
    pieces.extend([
        f'<line x1="{left:.0f}" y1="{initial_y:.2f}" x2="{right:.0f}" y2="{initial_y:.2f}" '
        'stroke="#777" stroke-width="1.5" stroke-dasharray="6 5"/>',
        f'<text x="{right-8:.0f}" y="{initial_y-8:.2f}" text-anchor="end" font-size="13" fill="#555">'
        f'Initial path equity: {initial_equity:.2f} USD</text>',
        f'<line x1="{left:.0f}" y1="{top:.0f}" x2="{left:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
        f'<line x1="{left:.0f}" y1="{bottom:.0f}" x2="{right:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
    ])
    coords = " ".join(f"{x_at(ts):.2f},{y_at(value):.2f}" for ts, value in points)
    if len(points) > 1:
        pieces.append(
            f'<polyline points="{coords}" fill="none" stroke="#059669" stroke-width="3" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
        )
    for ts, value in points:
        pieces.append(
            f'<circle cx="{x_at(ts):.2f}" cy="{y_at(value):.2f}" r="2.8" fill="#059669"/>'
        )
    latest_ts, latest_value = points[-1]
    latest_x, latest_y = x_at(latest_ts), y_at(latest_value)
    pieces.append(f'<circle cx="{latest_x:.2f}" cy="{latest_y:.2f}" r="5" fill="#059669"/>')
    pieces.append(
        f'<text x="{right-8:.0f}" y="{latest_y-12:.2f}" text-anchor="end" font-size="13" '
        f'fill="#047857">Latest: {latest_value:,.4f} USD</text>'
    )
    for ts, anchor, x in (
        (min_ts, "start", left),
        ((min_ts + max_ts) // 2, "middle", (left + right) / 2),
        (max_ts, "end", right),
    ):
        date_label = datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")
        time_label = datetime.fromtimestamp(ts, UTC).strftime("%H:%M UTC")
        pieces.append(
            f'<text x="{x:.2f}" y="432" text-anchor="{anchor}" font-size="15" '
            f'font-weight="bold" fill="#444">{date_label}</text>'
        )
        pieces.append(
            f'<text x="{x:.2f}" y="454" text-anchor="{anchor}" font-size="13" fill="#555">{time_label}</text>'
        )
    pieces.extend([
        f'<text x="{right:.0f}" y="475" text-anchor="end" font-size="12" fill="#777">'
        f'{len(points)} actual observations · {leverage_note} · USD</text>',
        '</g></svg>',
    ])
    return "".join(pieces)


def render_inverse_volatility_drawdown_curve_svg(
    rows: list[sqlite3.Row],
    initial_equity: Decimal,
) -> str:
    """Render inverse-path drawdown from its initial capital / rolling high-water mark."""
    peak = initial_equity
    points: list[tuple[int, float]] = []
    for row in rows:
        value = Decimal(row["equity"])
        peak = max(peak, value)
        drawdown = float((value / peak - Decimal(1)) * Decimal(100)) if peak > 0 else 0.0
        points.append((int(row["snapshot_ts"]), drawdown))

    title = "Kalshi Sortino — Inverse-Volatility Risk-Matched Drawdown"
    if not points:
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="320" '
            'viewBox="0 0 1200 320" role="img"><text x="600" y="160" '
            'text-anchor="middle" font-family="Arial,sans-serif" font-size="24">'
            'Waiting for inverse-volatility drawdown observations</text></svg>'
        )

    left, right, top, bottom = 112.0, 1145.0, 102.0, 390.0
    drawdowns = [value for _, value in points]
    worst = min([0.0, *drawdowns])
    best = max([0.0, *drawdowns])
    span = max(best - worst, 0.1)
    low = worst - span * 0.12
    high = best + span * 0.12
    min_ts, max_ts = points[0][0], points[-1][0]

    def x_at(ts: int) -> float:
        if max_ts == min_ts:
            return (left + right) / 2
        return left + (right - left) * (ts - min_ts) / (max_ts - min_ts)

    def y_at(value: float) -> float:
        return bottom - (value - low) / (high - low) * (bottom - top)

    zero_y = y_at(0.0)
    coords = " ".join(f"{x_at(ts):.2f},{y_at(value):.2f}" for ts, value in points)
    polygon = (
        f"{x_at(points[0][0]):.2f},{zero_y:.2f} "
        + coords + " "
        + f"{x_at(points[-1][0]):.2f},{zero_y:.2f}"
    )
    max_drawdown = worst

    pieces = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="480" '
        'viewBox="0 0 1200 480" role="img" aria-labelledby="inverse-dd-title inverse-dd-desc">',
        f'<title id="inverse-dd-title">{title}</title>',
        f'<desc id="inverse-dd-desc">Drawdown is calculated from initial path equity and the running '
        f'high-water mark. Worst observed drawdown: {max_drawdown:.4f}% across {len(points)} observations.</desc>',
        '<rect width="100%" height="100%" fill="#fff"/>',
        '<g font-family="Arial,sans-serif" fill="#222">',
        f'<text x="600" y="34" font-size="24" font-weight="bold" text-anchor="middle">{title}</text>',
        '<text x="600" y="66" font-size="14" fill="#666" text-anchor="middle">'
        'Drawdown = equity / prior high-water mark − 1 · includes initial path capital</text>',
    ]
    for i in range(5):
        frac = i / 4
        value = high - (high - low) * frac
        y = top + (bottom - top) * frac
        pieces.extend([
            f'<line x1="{left:.0f}" y1="{y:.2f}" x2="{right:.0f}" y2="{y:.2f}" stroke="#e5e7eb"/>',
            f'<text x="{left-12:.0f}" y="{y+5:.2f}" text-anchor="end" font-size="14" fill="#555">{value:.3f}%</text>',
        ])
    pieces.extend([
        f'<line x1="{left:.0f}" y1="{zero_y:.2f}" x2="{right:.0f}" y2="{zero_y:.2f}" '
        'stroke="#555" stroke-width="1.4"/>',
        f'<line x1="{left:.0f}" y1="{top:.0f}" x2="{left:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
        f'<line x1="{left:.0f}" y1="{bottom:.0f}" x2="{right:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
        f'<polygon points="{polygon}" fill="#b91c1c" opacity="0.12"/>',
    ])
    if len(points) > 1:
        pieces.append(
            f'<polyline points="{coords}" fill="none" stroke="#b91c1c" stroke-width="3" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
        )
    for ts, value in points:
        pieces.append(
            f'<circle cx="{x_at(ts):.2f}" cy="{y_at(value):.2f}" r="2.8" fill="#b91c1c"/>'
        )
    latest_ts, latest_value = points[-1]
    latest_x, latest_y = x_at(latest_ts), y_at(latest_value)
    pieces.append(f'<circle cx="{latest_x:.2f}" cy="{latest_y:.2f}" r="5" fill="#b91c1c"/>')
    pieces.append(
        f'<text x="{right-8:.0f}" y="{latest_y-12:.2f}" text-anchor="end" font-size="13" '
        f'fill="#991b1b">Latest: {latest_value:.4f}%</text>'
    )
    for ts, anchor, x in (
        (min_ts, "start", left),
        ((min_ts + max_ts) // 2, "middle", (left + right) / 2),
        (max_ts, "end", right),
    ):
        date_label = datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")
        time_label = datetime.fromtimestamp(ts, UTC).strftime("%H:%M UTC")
        pieces.append(
            f'<text x="{x:.2f}" y="432" text-anchor="{anchor}" font-size="15" '
            f'font-weight="bold" fill="#444">{date_label}</text>'
        )
        pieces.append(
            f'<text x="{x:.2f}" y="454" text-anchor="{anchor}" font-size="13" fill="#555">{time_label}</text>'
        )
    pieces.extend([
        f'<text x="{right:.0f}" y="475" text-anchor="end" font-size="12" fill="#777">'
        f'Worst observed drawdown: {max_drawdown:.4f}% · {len(points)} observations</text>',
        '</g></svg>',
    ])
    return "".join(pieces)


def export_reports(db: core.PaperDatabase, now_ts: int) -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    equal_rows = _rows(db, "SELECT * FROM equity_curve ORDER BY snapshot_ts")
    inverse_rows = _rows(db, "SELECT * FROM inverse_equity_curve ORDER BY snapshot_ts")
    initial = Decimal(db.get_meta("initial_equity_usd", str(core.INITIAL_EQUITY)))
    inverse_initial = Decimal(db.get_meta("inverse_initial_equity_usd", str(initial)))

    equal_by_ts = {int(r["snapshot_ts"]): r for r in equal_rows}
    inverse_by_ts = {int(r["snapshot_ts"]): r for r in inverse_rows}
    equity_export = []
    for ts in sorted(set(equal_by_ts).union(inverse_by_ts)):
        eq = equal_by_ts.get(ts)
        inv = inverse_by_ts.get(ts)
        equity_export.append([
            core.iso_utc(ts), _fmt(eq["equity"]) if eq else "",
            _fmt(inv["equity"]) if inv else "", _fmt(eq["cash"]) if eq else "",
            _fmt(inv["cash"]) if inv else "", _fmt(eq["unrealized_pnl"]) if eq else "",
            _fmt(inv["unrealized_pnl"]) if inv else "", _fmt(eq["long_exposure"]) if eq else "",
            _fmt(eq["short_exposure"]) if eq else "", _fmt(inv["long_exposure"]) if inv else "",
            _fmt(inv["short_exposure"]) if inv else "",
        ])
    core.export_csv(
        REPORTS_DIR / "equity_curve.csv",
        ["timestamp_utc","equal_exposure_equity_usd","inverse_volatility_risk_matched_equity_usd",
         "equal_cash_usd","inverse_volatility_cash_usd","equal_unrealized_pnl_usd",
         "inverse_volatility_unrealized_pnl_usd","equal_long_exposure_usd","equal_short_exposure_usd",
         "inverse_long_exposure_usd","inverse_short_exposure_usd"],
        equity_export,
    )
    (REPORTS_DIR / "equity_curve.svg").write_text(
        render_paired_equity_curve_svg(equal_rows, inverse_rows, initial), encoding="utf-8"
    )

    trade_export = []
    for r in _rows(db, "SELECT * FROM trades ORDER BY event_ts,id"):
        trade_export.append([
            core.iso_utc(r["event_ts"]), "equal_exposure", r["event"], r["ticker"], r["side"],
            r["quantity"], _fmt(r["price"]), _fmt(r["notional"]), _fmt(r["pnl"]),
            _fmt(r["position_id"]), _fmt(r["note"]),
        ])
    for r in _rows(db, "SELECT * FROM inverse_trades ORDER BY event_ts,id"):
        trade_export.append([
            core.iso_utc(r["event_ts"]), "inverse_volatility_risk_matched", r["event"],
            r["ticker"], r["side"], r["quantity"], _fmt(r["price"]), _fmt(r["notional"]),
            _fmt(r["pnl"]), _fmt(r["position_id"]), _fmt(r["note"]),
        ])
    trade_export.sort(key=lambda row: (row[0], row[1], row[2], row[9]))
    core.export_csv(
        REPORTS_DIR / "trade_history.csv",
        ["timestamp_utc","strategy_path","event","ticker","side","quantity","price_usd",
         "notional_usd","pnl_usd","position_id","note"],
        trade_export,
    )

    core.export_csv(
        REPORTS_DIR / "portfolio_ledger.csv",
        ["timestamp_utc","event_type","strategy_path","ticker","side","quantity","price_usd",
         "notional_usd","cash_usd","unrealized_pnl_usd","equity_usd","long_exposure_usd",
         "short_exposure_usd","net_exposure_usd","pnl_usd","position_id","details"],
        build_combined_ledger_rows(db),
    )

    allocations = _rows(db, "SELECT * FROM inverse_allocations ORDER BY rebalance_date")
    core.export_csv(
        REPORTS_DIR / "inverse_volatility_allocations.csv",
        ["rebalance_date_utc","long_ticker","short_ticker","long_daily_volatility",
         "short_daily_volatility","long_weight","short_weight","raw_leverage",
         "leverage_used","equal_exposure_target_daily_volatility",
         "inverse_path_estimated_daily_volatility","common_return_observations","leverage_capped"],
        ([r["rebalance_date"],r["long_ticker"],r["short_ticker"],r["long_volatility"],
          r["short_volatility"],r["long_weight"],r["short_weight"],r["raw_leverage"],
          r["leverage_used"],r["target_daily_volatility"],r["estimated_daily_volatility"],
          r["common_observations"],r["leverage_capped"]] for r in allocations),
    )
    latest_allocation = allocations[-1] if allocations else None
    (REPORTS_DIR / "inverse_volatility_equity_curve.svg").write_text(
        render_inverse_volatility_equity_curve_svg(inverse_rows, inverse_initial, latest_allocation),
        encoding="utf-8",
    )
    (REPORTS_DIR / "inverse_volatility_drawdown_curve.svg").write_text(
        render_inverse_volatility_drawdown_curve_svg(inverse_rows, inverse_initial),
        encoding="utf-8",
    )

    status_path = REPORTS_DIR / "STATUS.md"
    base = status_path.read_text(encoding="utf-8") if status_path.exists() else "# Kalshi Sortino Paper Simulation — STATUS\n"
    # The parallel comparison is a generated tail section. Replace it on every
    # export rather than appending another copy when this exporter is rerun.
    generated_marker = "\n<!-- BEGIN GENERATED PARALLEL PORTFOLIO SECTION -->"
    legacy_heading = "\n## Parallel portfolio comparison"
    if generated_marker in base:
        base = base.split(generated_marker, 1)[0].rstrip()
    elif legacy_heading in base:
        base = base.split(legacy_heading, 1)[0].rstrip()
    equal_latest = equal_rows[-1] if equal_rows else None
    inverse_latest = inverse_rows[-1] if inverse_rows else None
    inverse_initial = Decimal(db.get_meta("inverse_initial_equity_usd", str(initial)))
    inverse_positions = open_positions_for_path(db)
    latest_allocation = allocations[-1] if allocations else None
    section = [
        "",
        "## Parallel portfolio comparison",
        "",
        "Both paths use the same daily Sortino-selected long and short contracts and the same five-minute market snapshots.",
        "",
        "- 05:00 UTC is an operator-chosen daily decision cutoff, not an exchange-published official candle-close time. The cron normally first snapshots after it at 05:02 UTC.",
        "- The equal-exposure series preserves its legacy eight-per-side history for audit. Its observations before the first successful 62-return / one-per-side reset are not results of the new one-pair policy. Use the first successful new-policy reset as the start of the head-to-head comparison.",
        "- The inverse-volatility path starts with its own initial equity when activated; no pre-activation inverse-volatility performance is fabricated.",
        "",
        "| Path | Latest equity (USD) | Return since path start | Open positions |",
        "|---|---:|---:|---:|",
    ]
    if equal_latest:
        eq_value = Decimal(equal_latest["equity"])
        eq_return = (eq_value / initial - Decimal(1)) * Decimal(100) if initial else Decimal(0)
        section.append(
            f"| Equal exposure (50% long / 50% short) | {eq_value:.6f} | {eq_return:+.4f}% | {len(db.open_positions())} |"
        )
    if inverse_latest:
        inv_value = Decimal(inverse_latest["equity"])
        inv_return = (inv_value / inverse_initial - Decimal(1)) * Decimal(100) if inverse_initial else Decimal(0)
        section.append(
            f"| Inverse volatility, risk-matched | {inv_value:.6f} | {inv_return:+.4f}% | {len(inverse_positions)} |"
        )
    # Put live inverse-path leg sizes immediately below the portfolio comparison,
    # before the charts, so contract counts and USD notional are visible at a glance.
    weight_by_ticker: dict[str, float] = {}
    if latest_allocation:
        weight_by_ticker = {
            str(latest_allocation["long_ticker"]): float(latest_allocation["long_weight"]),
            str(latest_allocation["short_ticker"]): float(latest_allocation["short_weight"]),
        }
    section += [
        "",
        "### Current inverse-volatility leg sizes",
        "",
        "| Ticker | Side | Gross allocation | Contracts | Entry price | Executed entry notional (USD) | Target notional (USD) | Leverage |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for position in inverse_positions:
        quantity = Decimal(position["quantity"])
        entry_price = Decimal(position["entry_price"])
        executed_notional = abs(quantity * entry_price)
        weight = weight_by_ticker.get(str(position["ticker"]))
        weight_text = f"{weight:.2%}" if weight is not None else "—"
        quantity_text = format(quantity.normalize(), "f")
        entry_price_text = format(entry_price.normalize(), "f")
        target_notional_text = f"{Decimal(position['target_notional']):.2f}"
        leverage_text = f"{Decimal(position['leverage']):.4f}x"
        section.append(
            f"| {position['ticker']} | {position['side']} | {weight_text} | "
            f"{quantity_text} | {entry_price_text} | {executed_notional:.2f} | "
            f"{target_notional_text} | {leverage_text} |"
        )
    if not inverse_positions:
        section.append("| — | — | — | — | — | — | — | — |")
    section += [
        "",
        "Executed entry notional is actual contract quantity × entry price; target notional is the pre-rounding sizing target. Gross allocation is each leg's share of the pair's total notional.",
        "",
    ]

    latest_equal_attempt = db.connection.execute("""
        SELECT attempt_ts,outcome FROM rebalance_diagnostics
        WHERE strategy_path='equal_exposure' ORDER BY attempt_ts DESC LIMIT 1
    """).fetchone()
    latest_inverse_attempt = db.connection.execute("""
        SELECT attempt_ts,outcome FROM rebalance_diagnostics
        WHERE strategy_path='inverse_volatility_risk_matched'
        ORDER BY attempt_ts DESC LIMIT 1
    """).fetchone()
    equal_attempt_label = (
        f"{core.iso_utc(latest_equal_attempt['attempt_ts'])} ({latest_equal_attempt['outcome']})"
        if latest_equal_attempt else "not recorded"
    )
    inverse_attempt_label = (
        f"{core.iso_utc(latest_inverse_attempt['attempt_ts'])} ({latest_inverse_attempt['outcome']})"
        if latest_inverse_attempt else "not recorded"
    )
    section += [
        "",
        f"- Daily decision time: first scheduled five-minute snapshot at or after {core.REBALANCE_UTC} UTC (the configured cron normally first runs at :02).",
        f"- Last successful equal-exposure reset: {db.get_meta('last_rebalance_date', 'not yet completed')}; latest attempt: {equal_attempt_label}.",
        f"- Last successful inverse-volatility reset: {db.get_meta('inverse_last_rebalance_date', 'not yet completed')}; latest attempt: {inverse_attempt_label}.",
        f"- Inverse-volatility sizing: leg weights proportional to 1 / realized daily volatility; risk multiplier matches the equal-exposure pair's estimated daily volatility over the latest up to {LOOKBACK_OBSERVATIONS} aligned returns.",
        f"- Minimum aligned observations for risk sizing: {MIN_COMMON_OBSERVATIONS}; maximum leverage: {MAX_LEVERAGE:.1f}x. When the cap binds or the risk estimate is unavailable, the report does not claim an exact risk match.",
        "- The risk match is a historical estimate, not a guarantee of future realized risk. Each path maintains independent cash, positions, funding and P&L.",
        "",
        "### Inverse-volatility risk-matched equity path",
        "",
        "![Inverse-volatility risk-matched equity curve](inverse_volatility_equity_curve.svg)",
        "",
        "### Inverse-volatility risk-matched drawdown",
        "",
        "![Inverse-volatility risk-matched drawdown](inverse_volatility_drawdown_curve.svg)",
        "",
        "[Combined event ledger: both equity curves, opens, closes and funding events](portfolio_ledger.csv)",
        "",
        "[Combined trade history](trade_history.csv) · [Inverse-volatility sizing diagnostics](inverse_volatility_allocations.csv)",
        "",
    ]
    if latest_allocation:
        section += [
            "",
            f"- Latest pair: {latest_allocation['long_ticker']} long / {latest_allocation['short_ticker']} short.",
            f"- Inverse-vol weights: long {latest_allocation['long_weight']:.4f}, short {latest_allocation['short_weight']:.4f}.",
            f"- Risk target: {latest_allocation['target_daily_volatility']:.6%} daily; estimated after leverage: {latest_allocation['estimated_daily_volatility']:.6%}.",
            f"- Leverage used: {latest_allocation['leverage_used']:.4f}x (raw {latest_allocation['raw_leverage']:.4f}x); cap hit: {'yes' if latest_allocation['leverage_capped'] else 'no'}.",
        ]
    reset_ts = db.get_meta("decision_reset_ts")
    if reset_ts:
        section += [
            "",
            f"- Daily-decision marker reset audit: {core.iso_utc(int(reset_ts))} UTC; reason: {db.get_meta('decision_reset_reason', 'not recorded')}.",
            f"- Previous equal-exposure completion date: {db.get_meta('decision_reset_previous_equal_exposure_date', 'not recorded')}.",
            f"- Previous inverse-volatility completion date: {db.get_meta('decision_reset_previous_inverse_volatility_date', 'not recorded')}.",
            f"- One-time trigger commit SHA: {db.get_meta('decision_reset_trigger_sha', 'not recorded')}.",
        ]
    section = ["<!-- BEGIN GENERATED PARALLEL PORTFOLIO SECTION -->", *section,
                "<!-- END GENERATED PARALLEL PORTFOLIO SECTION -->"]
    status_path.write_text(
        base.rstrip() + "\n\n" + "\n".join(section) + "\n",
        encoding="utf-8",
    )
