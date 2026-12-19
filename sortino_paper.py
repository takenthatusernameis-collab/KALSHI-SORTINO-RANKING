from __future__ import annotations

import csv
import gzip
import html
import json
import logging
import math
import os
import sqlite3
import time
from datetime import datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote

import httpx

LOG = logging.getLogger("kalshi-sortino")
API_BASE = os.getenv("KALSHI_API_BASE", "https://external-api.kalshi.com/trade-api/v2").rstrip("/")
UTC = timezone.utc
PERPS_LAUNCH_TS = int(datetime(2026, 6, 1, tzinfo=UTC).timestamp())
SNAPSHOT_SECONDS = 300
FUNDING_SYNC_SECONDS = 6 * 60 * 60
HISTORY_SYNC_SECONDS = 20 * 60 * 60
MARK_MAX_AGE_SECONDS = 20 * 60
SORTINO_LOOKBACK_RETURNS = 63
MIN_HISTORY_RETURNS = SORTINO_LOOKBACK_RETURNS
POSITIONS_PER_SIDE = 1
PORTFOLIO_POLICY = (
    "rolling 63-observation daily-equivalent Sortino; at least 63 valid daily-equivalent returns; "
    "one long and one short"
)
INITIAL_EQUITY = Decimal(os.getenv("PAPER_INITIAL_EQUITY_USD", "1000"))
DB_PATH = Path(os.getenv("PAPER_DB_PATH", "state/kalshi_sortino.sqlite3"))
REPORTS_DIR = Path("reports")
REBALANCE_UTC = os.getenv("PAPER_REBALANCE_UTC_TIME", "14:30")


def now_utc() -> datetime:
    return datetime.now(UTC)


def epoch(dt: datetime) -> int:
    return int(dt.astimezone(UTC).timestamp())


def parse_timestamp(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        return number // 1000 if number > 10**12 else number
    if isinstance(value, str):
        candidate = value.strip()
        if not candidate:
            return None
        if candidate.isdigit():
            number = int(candidate)
            return number // 1000 if number > 10**12 else number
        try:
            parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return epoch(parsed)
        except ValueError:
            return None
    return None


def iso_utc(timestamp: int | None) -> str:
    return "" if timestamp is None else datetime.fromtimestamp(timestamp, UTC).isoformat()


def as_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def positive_decimal(value: Any) -> Decimal | None:
    result = as_decimal(value)
    return result if result is not None and result > 0 else None


def market_listing_timestamp(market: dict[str, Any]) -> int | None:
    # The published Perps schema currently has no listing-time field. Preserve
    # a timestamp only if Kalshi adds an explicit field in a future response.
    for key in ("listing_ts", "listing_time", "listed_at", "created_ts",
                "created_ts_ms", "created_time", "created_at"):
        parsed = parse_timestamp(market.get(key))
        if parsed is not None:
            return parsed
    return None


def valid_quotes(market: dict[str, Any]) -> tuple[Decimal | None, Decimal | None,
                                                   Decimal | None, Decimal | None]:
    bid = positive_decimal(market.get("bid"))
    ask = positive_decimal(market.get("ask"))
    bid_size = positive_decimal(market.get("bid_size_fp", market.get("bid_size")))
    ask_size = positive_decimal(market.get("ask_size_fp", market.get("ask_size")))
    # Kalshi documents a very large ask placeholder when no offer exists.
    if bid is None or bid_size is None:
        bid, bid_size = None, None
    if ask is None or ask_size is None or ask > Decimal("1000000000000"):
        ask, ask_size = None, None
    if bid is not None and ask is not None and ask <= bid:
        return None, None, None, None
    return bid, ask, bid_size, ask_size


def mark_from_market(market: dict[str, Any], at_ts: int) -> tuple[Decimal | None, str]:
    bid, ask, _, _ = valid_quotes(market)
    for field in ("liquidation_mark_price", "settlement_mark_price", "reference_price"):
        obj = market.get(field)
        if isinstance(obj, dict):
            px = positive_decimal(obj.get("price"))
            ts_ms = parse_timestamp(obj.get("ts_ms"))
            if px is not None and (ts_ms is None or at_ts - ts_ms <= MARK_MAX_AGE_SECONDS):
                return px, field
    if bid is not None and ask is not None:
        return (bid + ask) / Decimal(2), "bid_ask_midpoint"
    return None, "unavailable"


def market_is_perpetual(market: dict[str, Any]) -> bool:
    # The margin catalogue also includes rolling/dated futures whose response
    # may omit expiration_ts. Require the PERP ticker class as well as no expiry.
    ticker = str(market.get("ticker", "")).upper()
    return ticker.endswith("PERP") and market.get("expiration_ts") in (None, "")


def market_is_active(market: dict[str, Any]) -> bool:
    return str(market.get("status", "")).lower() == "active" and not (
        market.get("halt_sources") or []
    )


def market_is_open_now(market: dict[str, Any]) -> bool:
    schedule = market.get("schedule")
    if schedule is None:
        return True  # Kalshi specifies null for continuous/24x7 markets.
    if isinstance(schedule, dict) and isinstance(schedule.get("is_open"), bool):
        return schedule["is_open"]
    return False


def candle_close(candle: dict[str, Any]) -> Decimal | None:
    price = candle.get("price")
    if not isinstance(price, dict):
        return None
    # No-trade periods stay missing; never forward-fill or turn them into zero.
    return positive_decimal(price.get("close"))


def daily_returns(candles: Iterable[dict[str, Any]], cutoff_ts: int | None = None) -> list[float]:
    rows: list[tuple[int, Decimal]] = []
    for candle in candles:
        ts = parse_timestamp(candle.get("end_period_ts"))
        close = candle_close(candle)
        if ts is None or close is None or (cutoff_ts is not None and ts > cutoff_ts):
            continue
        rows.append((ts, close))
    rows.sort(key=lambda item: item[0])
    returns: list[float] = []
    previous: tuple[int, Decimal] | None = None
    for current in rows:
        if previous is not None and current[0] - previous[0] == 86400:
            returns.append(float(current[1] / previous[1] - Decimal(1)))
        previous = current
    return returns


def sortino_ratio(returns: Iterable[float], mar: float = 0.0) -> float | None:
    values = [float(value) for value in returns if math.isfinite(float(value))]
    if not values:
        return None
    excess = [value - mar for value in values]
    downside = math.sqrt(sum(min(value, 0.0) ** 2 for value in excess) / len(excess))
    if downside == 0:
        return None
    return (sum(excess) / len(excess)) / downside


class KalshiPerpsClient:
    def __init__(self) -> None:
        self.http = httpx.Client(
            base_url=API_BASE,
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={"User-Agent": "kalshi-sortino-paper/1.0"},
        )

    def close(self) -> None:
        self.http.close()

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(6):
            try:
                response = self.http.get(path, params=params)
                if response.status_code == 429 or response.status_code in (500, 502, 503, 504):
                    wait = min(2 ** attempt, 30)
                    LOG.warning("HTTP %s for %s; retrying in %ss", response.status_code, path, wait)
                    time.sleep(wait)
                    continue
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict):
                    raise ValueError(f"Expected JSON object from {path}")
                return payload
            except (httpx.TimeoutException, httpx.TransportError, ValueError) as exc:
                last_error = exc
                if attempt == 5:
                    break
                time.sleep(min(2 ** attempt, 30))
        raise RuntimeError(f"Kalshi API request failed: {path}: {last_error}")

    def list_markets(self) -> list[dict[str, Any]]:
        # GET /margin/markets is a single non-paginated response in the Perps API.
        rows = self.get("/margin/markets").get("markets")
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise ValueError("Unexpected /margin/markets response: markets is not a list")
        return [row for row in rows if isinstance(row, dict)]

    def candlesticks(self, ticker: str, start_ts: int, end_ts: int) -> list[dict[str, Any]]:
        path = f"/margin/markets/{quote(ticker, safe='')}/candlesticks"
        rows = self.get(path, {
            "start_ts": start_ts, "end_ts": end_ts, "period_interval": 1440,
            "include_latest_before_start": "false",
        }).get("candlesticks")
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise ValueError(f"Unexpected candlestick response for {ticker}")
        return [row for row in rows if isinstance(row, dict)]

    def historical_funding(self, ticker: str, start_ts: int, end_ts: int) -> list[dict[str, Any]]:
        rows = self.get("/margin/funding_rates/historical", {
            "ticker": ticker, "start_ts": start_ts, "end_ts": end_ts,
        }).get("funding_rates")
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise ValueError(f"Unexpected funding response for {ticker}")
        return [row for row in rows if isinstance(row, dict)]


class PaperDatabase:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self._schema()

    def _schema(self) -> None:
        self.connection.executescript("""
        CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS markets (
            ticker TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL,
            asset_class TEXT, expiration_ts INTEGER, listing_ts INTEGER,
            listing_ts_source TEXT NOT NULL, first_candle_ts INTEGER, last_candle_ts INTEGER,
            candle_sync_at INTEGER, funding_sync_at INTEGER, market_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS candles (
            ticker TEXT NOT NULL, end_ts INTEGER NOT NULL, close TEXT NOT NULL, volume TEXT,
            PRIMARY KEY (ticker, end_ts)
        );
        CREATE TABLE IF NOT EXISTS funding_rates (
            ticker TEXT NOT NULL, funding_ts INTEGER NOT NULL, funding_rate TEXT NOT NULL,
            mark_price TEXT NOT NULL, PRIMARY KEY (ticker, funding_ts)
        );
        CREATE TABLE IF NOT EXISTS snapshots (
            ticker TEXT NOT NULL, bucket_ts INTEGER NOT NULL, snapshot_ts INTEGER NOT NULL,
            status TEXT NOT NULL, mark_price TEXT, mark_source TEXT NOT NULL, bid TEXT, ask TEXT,
            bid_size TEXT, ask_size TEXT, market_open INTEGER NOT NULL,
            PRIMARY KEY (ticker, bucket_ts)
        );
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL, side TEXT NOT NULL,
            quantity TEXT NOT NULL, entry_price TEXT NOT NULL, entry_ts INTEGER NOT NULL,
            rebalance_date TEXT NOT NULL, is_open INTEGER NOT NULL DEFAULT 1,
            exit_price TEXT, exit_ts INTEGER, realized_price_pnl TEXT,
            funding_pnl TEXT NOT NULL DEFAULT '0', entry_source TEXT NOT NULL, exit_source TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_positions_open ON positions(is_open, ticker);
        CREATE TABLE IF NOT EXISTS funding_applied (
            position_id INTEGER NOT NULL, funding_ts INTEGER NOT NULL, amount TEXT NOT NULL,
            PRIMARY KEY (position_id, funding_ts),
            FOREIGN KEY (position_id) REFERENCES positions(id)
        );
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_ts INTEGER NOT NULL, event TEXT NOT NULL,
            ticker TEXT NOT NULL, side TEXT NOT NULL, quantity TEXT NOT NULL, price TEXT,
            notional TEXT, pnl TEXT, position_id INTEGER, note TEXT
        );
        CREATE TABLE IF NOT EXISTS rankings (
            rebalance_date TEXT NOT NULL, ticker TEXT NOT NULL, sortino REAL NOT NULL,
            observations INTEGER NOT NULL, rank INTEGER NOT NULL, selected_side TEXT NOT NULL,
            history_start_ts INTEGER, PRIMARY KEY (rebalance_date, ticker)
        );
        CREATE TABLE IF NOT EXISTS equity_curve (
            snapshot_ts INTEGER PRIMARY KEY, cash TEXT NOT NULL, unrealized_pnl TEXT NOT NULL,
            equity TEXT NOT NULL, long_exposure TEXT NOT NULL, short_exposure TEXT NOT NULL,
            net_exposure TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rebalance_diagnostics (
            strategy_path TEXT NOT NULL, attempt_ts INTEGER NOT NULL,
            rebalance_date TEXT NOT NULL, selected_long TEXT NOT NULL,
            selected_short TEXT NOT NULL, outcome TEXT NOT NULL, details TEXT NOT NULL,
            open_positions_before INTEGER NOT NULL, open_positions_after INTEGER NOT NULL,
            PRIMARY KEY(strategy_path, attempt_ts)
        );
        CREATE INDEX IF NOT EXISTS idx_rebalance_diagnostics_time
            ON rebalance_diagnostics(attempt_ts, strategy_path);
        """)
        ranking_columns = {
            row["name"] for row in self.connection.execute("PRAGMA table_info(rankings)")
        }
        if "policy" not in ranking_columns:
            self.connection.execute(
                "ALTER TABLE rankings ADD COLUMN policy TEXT NOT NULL "
                "DEFAULT 'legacy_cumulative_available_history'"
            )
        if "available_observations" not in ranking_columns:
            self.connection.execute(
                "ALTER TABLE rankings ADD COLUMN available_observations INTEGER NOT NULL DEFAULT 0"
            )
        self.connection.commit()

    def close(self) -> None:
        self.connection.commit()
        self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.connection.close()

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.connection.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: Any) -> None:
        self.connection.execute(
            "INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def cash(self) -> Decimal:
        value = self.get_meta("cash_usd")
        if value is None:
            self.set_meta("cash_usd", INITIAL_EQUITY)
            self.set_meta("initial_equity_usd", INITIAL_EQUITY)
            # Do not commit here: cash() may be called inside a rebalance
            # savepoint. The caller owns the surrounding transaction.
            return INITIAL_EQUITY
        return Decimal(value)

    def set_cash(self, value: Decimal) -> None:
        self.set_meta("cash_usd", value)

    def upsert_market(self, market: dict[str, Any]) -> None:
        ticker = str(market.get("ticker", "")).strip()
        if not ticker:
            return
        listing_ts = market_listing_timestamp(market)
        expiration_ts = parse_timestamp(market.get("expiration_ts"))
        existing = self.connection.execute(
            "SELECT listing_ts,first_candle_ts,last_candle_ts,candle_sync_at,funding_sync_at FROM markets WHERE ticker=?",
            (ticker,),
        ).fetchone()
        if existing and listing_ts is None:
            listing_ts = existing["listing_ts"]
        listing_source = "api_field" if listing_ts is not None else "not_exposed_by_current_schema"
        self.connection.execute("""
            INSERT INTO markets(ticker,title,status,asset_class,expiration_ts,listing_ts,
                listing_ts_source,first_candle_ts,last_candle_ts,candle_sync_at,funding_sync_at,market_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(ticker) DO UPDATE SET title=excluded.title,status=excluded.status,
                asset_class=excluded.asset_class,expiration_ts=excluded.expiration_ts,
                listing_ts=COALESCE(excluded.listing_ts,markets.listing_ts),
                listing_ts_source=CASE WHEN excluded.listing_ts IS NOT NULL THEN 'api_field'
                                       ELSE markets.listing_ts_source END,
                market_json=excluded.market_json
        """, (
            ticker, str(market.get("title", ticker)), str(market.get("status", "")),
            market.get("asset_class"), expiration_ts, listing_ts, listing_source,
            existing["first_candle_ts"] if existing else None,
            existing["last_candle_ts"] if existing else None,
            existing["candle_sync_at"] if existing else None,
            existing["funding_sync_at"] if existing else None,
            json.dumps(market, sort_keys=True, default=str),
        ))

    def market_row(self, ticker: str) -> sqlite3.Row | None:
        return self.connection.execute("SELECT * FROM markets WHERE ticker=?", (ticker,)).fetchone()

    def upsert_candles(self, ticker: str, candles: list[dict[str, Any]], synced_at: int) -> int:
        for candle in candles:
            ts = parse_timestamp(candle.get("end_period_ts"))
            close = candle_close(candle)
            if ts is None or close is None:
                continue
            volume = as_decimal(candle.get("volume_fp", candle.get("volume")))
            self.connection.execute("""
                INSERT INTO candles(ticker,end_ts,close,volume) VALUES(?,?,?,?)
                ON CONFLICT(ticker,end_ts) DO UPDATE SET close=excluded.close,volume=excluded.volume
            """, (ticker, ts, str(close), str(volume) if volume is not None else None))
        bounds = self.connection.execute(
            "SELECT MIN(end_ts) AS first_ts,MAX(end_ts) AS last_ts FROM candles WHERE ticker=?",
            (ticker,),
        ).fetchone()
        self.connection.execute(
            "UPDATE markets SET first_candle_ts=?,last_candle_ts=?,candle_sync_at=? WHERE ticker=?",
            (bounds["first_ts"], bounds["last_ts"], synced_at, ticker),
        )
        return len(candles)

    def candles(self, ticker: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT end_ts,close,volume FROM candles WHERE ticker=? ORDER BY end_ts", (ticker,)
        )
        return [
            {"end_period_ts": r["end_ts"], "price": {"close": r["close"]}, "volume": r["volume"]}
            for r in rows
        ]

    def latest_candle_ts(self, ticker: str) -> int | None:
        row = self.connection.execute(
            "SELECT MAX(end_ts) AS ts FROM candles WHERE ticker=?", (ticker,)
        ).fetchone()
        return row["ts"] if row else None

    def upsert_funding(self, ticker: str, rates: list[dict[str, Any]], synced_at: int) -> int:
        inserted = 0
        for item in rates:
            ts = parse_timestamp(item.get("funding_time"))
            rate = as_decimal(item.get("funding_rate"))
            mark = positive_decimal(item.get("mark_price_dollars", item.get("mark_price")))
            if ts is None or rate is None or mark is None:
                continue
            cursor = self.connection.execute("""
                INSERT OR IGNORE INTO funding_rates(ticker,funding_ts,funding_rate,mark_price)
                VALUES(?,?,?,?)
            """, (ticker, ts, str(rate), str(mark)))
            inserted += max(cursor.rowcount, 0)
        self.connection.execute(
            "UPDATE markets SET funding_sync_at=? WHERE ticker=?", (synced_at, ticker)
        )
        return inserted

    def funding_for_ticker(self, ticker: str, after_ts: int = 0) -> list[sqlite3.Row]:
        return list(self.connection.execute(
            "SELECT * FROM funding_rates WHERE ticker=? AND funding_ts>? ORDER BY funding_ts",
            (ticker, after_ts),
        ))

    def record_snapshot(self, ticker: str, bucket_ts: int, snapshot_ts: int,
                        market: dict[str, Any], mark: Decimal | None, mark_source: str) -> None:
        bid, ask, bid_size, ask_size = valid_quotes(market)
        self.connection.execute("""
            INSERT INTO snapshots(ticker,bucket_ts,snapshot_ts,status,mark_price,mark_source,
                bid,ask,bid_size,ask_size,market_open)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(ticker,bucket_ts) DO UPDATE SET snapshot_ts=excluded.snapshot_ts,
                status=excluded.status,mark_price=excluded.mark_price,mark_source=excluded.mark_source,
                bid=excluded.bid,ask=excluded.ask,bid_size=excluded.bid_size,
                ask_size=excluded.ask_size,market_open=excluded.market_open
        """, (
            ticker, bucket_ts, snapshot_ts, str(market.get("status", "")),
            str(mark) if mark is not None else None, mark_source,
            str(bid) if bid is not None else None, str(ask) if ask is not None else None,
            str(bid_size) if bid_size is not None else None,
            str(ask_size) if ask_size is not None else None,
            int(market_is_active(market) and market_is_open_now(market)),
        ))

    def latest_snapshot(self, ticker: str) -> sqlite3.Row | None:
        return self.connection.execute(
            "SELECT * FROM snapshots WHERE ticker=? ORDER BY bucket_ts DESC LIMIT 1", (ticker,)
        ).fetchone()

    def open_positions(self) -> list[sqlite3.Row]:
        return list(self.connection.execute("SELECT * FROM positions WHERE is_open=1 ORDER BY ticker"))

    def append_trade(self, event_ts: int, event: str, ticker: str, side: str,
                     quantity: Decimal, price: Decimal | None, pnl: Decimal | None,
                     position_id: int | None, note: str = "") -> None:
        notional = abs(quantity * price) if price is not None else None
        self.connection.execute("""
            INSERT INTO trades(event_ts,event,ticker,side,quantity,price,notional,pnl,position_id,note)
            VALUES(?,?,?,?,?,?,?,?,?,?)
        """, (
            event_ts, event, ticker, side, str(quantity), str(price) if price is not None else None,
            str(notional) if notional is not None else None, str(pnl) if pnl is not None else None,
            position_id, note,
        ))

    def equity_mark(self, current: dict[str, dict[str, Any]]) -> dict[str, Decimal]:
        cash = self.cash()
        unrealized = Decimal(0)
        long_exposure = Decimal(0)
        short_exposure = Decimal(0)
        for position in self.open_positions():
            info = current.get(position["ticker"], {})
            mark = info.get("mark")
            if mark is None:
                snap = self.latest_snapshot(position["ticker"])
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

    def record_equity(self, timestamp: int, values: dict[str, Decimal]) -> None:
        self.connection.execute("""
            INSERT OR REPLACE INTO equity_curve(snapshot_ts,cash,unrealized_pnl,equity,
                long_exposure,short_exposure,net_exposure) VALUES(?,?,?,?,?,?,?)
        """, (
            timestamp, str(values["cash"]), str(values["unrealized"]), str(values["equity"]),
            str(values["long_exposure"]), str(values["short_exposure"]), str(values["net_exposure"]),
        ))

    def store_rankings(self, rebalance_date: str, ranked: list[dict[str, Any]],
                       long_tickers: set[str], short_tickers: set[str]) -> None:
        self.connection.execute("DELETE FROM rankings WHERE rebalance_date=?", (rebalance_date,))
        for rank, item in enumerate(ranked, 1):
            ticker = item["ticker"]
            side = "long" if ticker in long_tickers else "short" if ticker in short_tickers else "not_selected"
            self.connection.execute("""
                INSERT INTO rankings(
                    rebalance_date,ticker,sortino,observations,rank,selected_side,
                    history_start_ts,policy,available_observations
                ) VALUES(?,?,?,?,?,?,?,?,?)
            """, (
                rebalance_date, ticker, item["sortino"], item["observations"], rank, side,
                item.get("history_start_ts"), item.get("policy", PORTFOLIO_POLICY),
                item.get("available_observations", item["observations"]),
            ))


def should_sync(last_sync: int | None, now_ts: int, interval: int) -> bool:
    return last_sync is None or now_ts - last_sync >= interval


def sync_historical_data(client: KalshiPerpsClient, db: PaperDatabase,
                         perpetual_markets: list[dict[str, Any]], now_ts: int) -> list[str]:
    warnings: list[str] = []
    for market in perpetual_markets:
        ticker = str(market.get("ticker", ""))
        if not ticker:
            continue
        row = db.market_row(ticker)
        if row is None:
            continue
        if should_sync(row["candle_sync_at"], now_ts, HISTORY_SYNC_SECONDS):
            last_candle = db.latest_candle_ts(ticker)
            start_ts = PERPS_LAUNCH_TS if last_candle is None else max(PERPS_LAUNCH_TS, last_candle - 2 * 86400)
            try:
                bars = client.candlesticks(ticker, start_ts, now_ts)
                db.upsert_candles(ticker, bars, now_ts)
            except Exception as exc:
                warnings.append(f"daily history {ticker}: {exc}")
                LOG.exception("Daily history sync failed for %s", ticker)
        row = db.market_row(ticker)
        if str(market.get("status", "")).lower() == "active" and (
            row is None or should_sync(row["funding_sync_at"], now_ts, FUNDING_SYNC_SECONDS)
        ):
            try:
                rates = client.historical_funding(ticker, max(PERPS_LAUNCH_TS, now_ts - 3 * 86400), now_ts)
                db.upsert_funding(ticker, rates, now_ts)
            except Exception as exc:
                warnings.append(f"funding history {ticker}: {exc}")
                LOG.exception("Funding history sync failed for %s", ticker)
    return warnings


def apply_new_funding(db: PaperDatabase) -> int:
    cash = db.cash()
    applied_count = 0
    for position in db.open_positions():
        ticker = position["ticker"]
        position_id = int(position["id"])
        entry_ts = int(position["entry_ts"])
        side_sign = Decimal(1) if position["side"] == "long" else Decimal(-1)
        quantity = Decimal(position["quantity"])
        for rate in db.funding_for_ticker(ticker, entry_ts):
            funding_ts = int(rate["funding_ts"])
            amount = -side_sign * quantity * Decimal(rate["mark_price"]) * Decimal(rate["funding_rate"])
            cursor = db.connection.execute("""
                INSERT OR IGNORE INTO funding_applied(position_id,funding_ts,amount) VALUES(?,?,?)
            """, (position_id, funding_ts, str(amount)))
            if cursor.rowcount:
                cash += amount
                previous = db.connection.execute(
                    "SELECT funding_pnl FROM positions WHERE id=?", (position_id,)
                ).fetchone()
                new_funding = Decimal(previous["funding_pnl"]) + amount
                db.connection.execute(
                    "UPDATE positions SET funding_pnl=? WHERE id=?", (str(new_funding), position_id)
                )
                db.append_trade(
                    funding_ts, "FUNDING", ticker, position["side"], quantity,
                    Decimal(rate["mark_price"]), amount, position_id,
                    "Settled Kalshi funding; positive funding is paid by longs and received by shorts",
                )
                applied_count += 1
    db.set_cash(cash)
    return applied_count


def position_execution_price(market: dict[str, Any], side: str,
                             action: str, at_ts: int | None = None) -> tuple[Decimal | None, str]:
    bid, ask, _, _ = valid_quotes(market)
    mark, source = mark_from_market(market, at_ts if at_ts is not None else epoch(now_utc()))
    if not market_is_active(market) or not market_is_open_now(market):
        return mark, f"mark_fallback:market_not_open_or_active:{source}"
    if action == "open":
        if side == "long" and ask is not None:
            return ask, "ask"
        if side == "short" and bid is not None:
            return bid, "bid"
    else:
        if side == "long" and bid is not None:
            return bid, "bid"
        if side == "short" and ask is not None:
            return ask, "ask"
    return mark, f"mark_fallback:{source}"


def prepare_entry_order(
    ticker: str,
    side: str,
    target_notional: Decimal,
    current: dict[str, dict[str, Any]],
    at_ts: int,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one complete paper entry without mutating portfolio state."""
    info = current.get(ticker)
    if not info or not isinstance(info.get("market"), dict):
        return None, "missing_current_market_snapshot"
    market = info["market"]
    if not market_is_active(market):
        return None, f"market_inactive_or_halted:{market.get('status', 'unknown')}"
    if not market_is_open_now(market):
        return None, "market_closed"
    if info.get("mark") is None:
        return None, "missing_fresh_mark"
    if side not in ("long", "short"):
        return None, f"invalid_side:{side}"
    if target_notional <= 0:
        return None, f"invalid_target_notional:{target_notional}"

    price, source = position_execution_price(market, side, "open", at_ts=at_ts)
    if price is None or price <= 0:
        return None, "missing_valid_entry_price"

    quantity = target_notional / price
    if bool(market.get("fractional_trading_enabled", False)):
        quantity = quantity.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    else:
        quantity = quantity.to_integral_value(rounding=ROUND_DOWN)
    minimum = positive_decimal(
        market.get("minimum_quantity_fp", market.get("minimum_quantity"))
    ) or Decimal(0)
    if quantity <= 0:
        return None, f"quantity_rounds_to_zero:target={target_notional};price={price}"
    if quantity < minimum:
        return None, f"below_minimum_quantity:{quantity}<{minimum}"

    bid, ask, bid_size, ask_size = valid_quotes(market)
    displayed_price = ask if side == "long" else bid
    displayed_size = ask_size if side == "long" else bid_size
    if displayed_price is not None and displayed_size is not None and quantity > displayed_size:
        return None, f"insufficient_displayed_size:{quantity}>{displayed_size}"

    return {
        "ticker": ticker, "side": side, "quantity": quantity, "price": price,
        "source": source, "target_notional": target_notional,
        "warning": "displayed_size_unavailable" if displayed_price is not None and displayed_size is None else "",
    }, None


def close_all_positions(db: PaperDatabase, current: dict[str, dict[str, Any]],
                         now_ts: int) -> bool:
    positions = db.open_positions()
    cash = db.cash()
    closing: list[tuple[sqlite3.Row, Decimal, str, Decimal]] = []
    for position in positions:
        ticker = str(position["ticker"])
        info = current.get(ticker, {})
        market = info.get("market")
        if market is None:
            snap = db.latest_snapshot(ticker)
            if (not snap or snap["mark_price"] is None
                    or now_ts - int(snap["snapshot_ts"]) > MARK_MAX_AGE_SECONDS):
                db.set_meta("equal_close_diagnostic_json", json.dumps({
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
        if not market_is_active(market):
            db.set_meta("equal_close_diagnostic_json", json.dumps({
                "ticker": ticker, "reason": "held_market_inactive_or_halted"
            }, sort_keys=True))
            return False
        if not market_is_open_now(market):
            db.set_meta("equal_close_diagnostic_json", json.dumps({
                "ticker": ticker, "reason": "held_market_closed"
            }, sort_keys=True))
            return False
        price, source = position_execution_price(market, position["side"], "close", at_ts=now_ts)
        if price is None or price <= 0 or source.startswith("mark_fallback:market_not_open_or_active"):
            db.set_meta("equal_close_diagnostic_json", json.dumps({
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
            UPDATE positions SET is_open=0,exit_price=?,exit_ts=?,realized_price_pnl=?,exit_source=?
            WHERE id=?
        """, (str(price), now_ts, str(pnl), source, position["id"]))
        db.append_trade(
            now_ts, "CLOSE", position["ticker"], position["side"],
            Decimal(position["quantity"]), price, pnl, int(position["id"]), source,
        )
    db.set_cash(cash)
    db.set_meta("equal_close_diagnostic_json", json.dumps({"result": "all_held_positions_closable"}))
    return True


def choose_ranked(ranked: list[dict[str, Any]],
                  current: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Choose one highest-Sortino long and one lowest-Sortino short."""
    tradable = [
        item for item in ranked
        if item["ticker"] in current
        and current[item["ticker"]].get("mark") is not None
        and market_is_open_now(current[item["ticker"]]["market"])
    ]
    if len(tradable) < 2:
        return [], []
    return (
        tradable[:POSITIONS_PER_SIDE],
        list(reversed(tradable[-POSITIONS_PER_SIDE:])),
    )


def open_positions(db: PaperDatabase, longs: list[dict[str, Any]],
                   shorts: list[dict[str, Any]], current: dict[str, dict[str, Any]],
                   now_ts: int, rebalance_date: str) -> int:
    equity = db.cash()
    diagnostic: dict[str, Any] = {
        "target_equity": str(equity),
        "selected_long": [item.get("ticker", "") for item in longs],
        "selected_short": [item.get("ticker", "") for item in shorts],
        "rejections": [], "warnings": [],
    }
    if equity <= 0 or not longs or not shorts:
        diagnostic["rejections"].append(
            "non_positive_equity" if equity <= 0 else "missing_long_or_short_candidates"
        )
        db.set_meta("equal_entry_diagnostic_json", json.dumps(diagnostic, sort_keys=True))
        return 0

    prepared: list[dict[str, Any]] = []
    for side, items in (("long", longs), ("short", shorts)):
        target_per_slot = equity / Decimal(2) / Decimal(len(items))
        for item in items:
            ticker = str(item.get("ticker", ""))
            order, reason = prepare_entry_order(
                ticker, side, target_per_slot, current, now_ts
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
    expected = len(longs) + len(shorts)
    if diagnostic["rejections"] or len(prepared) != expected:
        db.set_meta("equal_entry_diagnostic_json", json.dumps(diagnostic, sort_keys=True))
        return 0

    for order in prepared:
        cursor = db.connection.execute("""
            INSERT INTO positions(ticker,side,quantity,entry_price,entry_ts,rebalance_date,
                is_open,funding_pnl,entry_source)
            VALUES(?,?,?,?,?,?,1,'0',?)
        """, (
            order["ticker"], order["side"], str(order["quantity"]), str(order["price"]),
            now_ts, rebalance_date, order["source"],
        ))
        position_id = int(cursor.lastrowid)
        db.append_trade(
            now_ts, "OPEN", order["ticker"], order["side"], order["quantity"],
            order["price"], Decimal(0), position_id, order["source"],
        )
    diagnostic["opened_positions"] = len(prepared)
    db.set_meta("equal_entry_diagnostic_json", json.dumps(diagnostic, sort_keys=True))
    return len(prepared)


def build_rankings(db: PaperDatabase, active_perpetuals: list[dict[str, Any]],
                   cutoff_ts: int) -> list[dict[str, Any]]:
    ranked: list[dict[str, Any]] = []
    for market in active_perpetuals:
        ticker = str(market.get("ticker", ""))
        if not ticker:
            continue
        available_returns = daily_returns(db.candles(ticker), cutoff_ts)
        available_observations = len(available_returns)
        if available_observations < MIN_HISTORY_RETURNS:
            continue
        sample_returns = available_returns[-SORTINO_LOOKBACK_RETURNS:]
        score = sortino_ratio(sample_returns, mar=0.0)
        if score is None or not math.isfinite(score):
            continue
        row = db.market_row(ticker)
        ranked.append({
            "ticker": ticker,
            "sortino": score,
            "observations": len(sample_returns),
            "available_observations": available_observations,
            "policy": PORTFOLIO_POLICY,
            "history_start_ts": row["first_candle_ts"] if row else None,
        })
    ranked.sort(key=lambda item: (-item["sortino"], item["ticker"]))
    return ranked


def utc_rebalance_due(now: datetime) -> bool:
    try:
        hour, minute = (int(part) for part in REBALANCE_UTC.split(":", 1))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except ValueError as exc:
        raise ValueError("PAPER_REBALANCE_UTC_TIME must be HH:MM in UTC") from exc
    utc_now = now.astimezone(UTC)
    return (utc_now.hour, utc_now.minute) >= (hour, minute)


def selection_filter_diagnostics(
    ranked: list[dict[str, Any]],
    current: dict[str, dict[str, Any]],
) -> list[dict[str, str]]:
    """Explain why high/low-ranked candidates were excluded from a decision."""
    rejected: list[dict[str, str]] = []
    for item in ranked:
        ticker = str(item.get("ticker", ""))
        info = current.get(ticker)
        reason = ""
        if not info or not isinstance(info.get("market"), dict):
            reason = "missing_current_market_snapshot"
        elif not market_is_active(info["market"]):
            reason = "market_inactive_or_halted"
        elif not market_is_open_now(info["market"]):
            reason = "market_closed"
        elif info.get("mark") is None:
            reason = "missing_fresh_mark"
        if reason:
            rejected.append({"ticker": ticker, "reason": reason})
    return rejected[:20]


def record_rebalance_diagnostic(
    db: PaperDatabase,
    strategy_path: str,
    attempt_ts: int,
    rebalance_date: str,
    selected_long: str,
    selected_short: str,
    outcome: str,
    details: Any,
    open_positions_before: int,
    open_positions_after: int,
) -> None:
    """Persist an auditable decision/rejection record for either portfolio path."""
    detail_text = details if isinstance(details, str) else json.dumps(
        details, sort_keys=True, default=str
    )
    db.connection.execute("""
        INSERT OR REPLACE INTO rebalance_diagnostics(
            strategy_path,attempt_ts,rebalance_date,selected_long,selected_short,
            outcome,details,open_positions_before,open_positions_after
        ) VALUES(?,?,?,?,?,?,?,?,?)
    """, (
        strategy_path, attempt_ts, rebalance_date, selected_long, selected_short,
        outcome, detail_text, open_positions_before, open_positions_after,
    ))
    db.set_meta(f"{strategy_path}_last_rebalance_outcome", outcome)
    db.set_meta(f"{strategy_path}_last_rebalance_details", detail_text)


def perform_daily_rebalance(db: PaperDatabase, active_perpetuals: list[dict[str, Any]],
                             current: dict[str, dict[str, Any]], now: datetime) -> tuple[bool, str]:
    rebalance_date = now.astimezone(UTC).date().isoformat()
    if db.get_meta("last_rebalance_date") == rebalance_date:
        return False, "already_rebalanced_today"
    if not utc_rebalance_due(now):
        return False, "before_daily_reset_time"
    now_ts = epoch(now)
    ranked = build_rankings(db, active_perpetuals, now_ts)
    longs, shorts = choose_ranked(ranked, current)
    positions_before = len(db.open_positions())
    selected_long = ",".join(str(item["ticker"]) for item in longs)
    selected_short = ",".join(str(item["ticker"]) for item in shorts)

    if not longs or not shorts:
        details = {
            "rankable_candidates": len(ranked),
            "candidate_exclusions": selection_filter_diagnostics(ranked, current),
            "reason": "no_tradable_long_short_pair",
        }
        record_rebalance_diagnostic(
            db, "equal_exposure", now_ts, rebalance_date, selected_long,
            selected_short, "no_eligible_pair", details, positions_before, positions_before,
        )
        return False, f"no_eligible_long_short_pair:rankable={len(ranked)}"

    savepoint = "equal_exposure_rebalance"
    db.connection.execute(f"SAVEPOINT {savepoint}")
    savepoint_active = True
    try:
        if not close_all_positions(db, current, now_ts):
            close_detail = db.get_meta("equal_close_diagnostic_json", "close_validation_failed")
            db.connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            savepoint_active = False
            record_rebalance_diagnostic(
                db, "equal_exposure", now_ts, rebalance_date, selected_long,
                selected_short, "existing_book_close_blocked", close_detail,
                positions_before, len(db.open_positions()),
            )
            return False, "existing_book_close_blocked"

        opened = open_positions(db, longs, shorts, current, now_ts, rebalance_date)
        expected = len(longs) + len(shorts)
        entry_detail = db.get_meta("equal_entry_diagnostic_json", "{}")
        if opened != expected:
            db.connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            savepoint_active = False
            record_rebalance_diagnostic(
                db, "equal_exposure", now_ts, rebalance_date, selected_long,
                selected_short, "replacement_entry_rejected", entry_detail,
                positions_before, len(db.open_positions()),
            )
            return False, f"replacement_entry_rejected:{opened}/{expected}"

        long_set = {item["ticker"] for item in longs}
        short_set = {item["ticker"] for item in shorts}
        db.store_rankings(rebalance_date, ranked, long_set, short_set)
        db.set_meta("last_rebalance_date", rebalance_date)
        db.set_meta("last_rebalance_ts", now_ts)
        db.set_meta("last_ranked_count", len(ranked))
        db.set_meta("last_longs", ",".join(sorted(long_set)))
        db.set_meta("last_shorts", ",".join(sorted(short_set)))
        db.set_meta("last_rebalance_policy", PORTFOLIO_POLICY)
        record_rebalance_diagnostic(
            db, "equal_exposure", now_ts, rebalance_date, selected_long,
            selected_short, "success", {
                "opened_positions": opened, "entry_validation": entry_detail,
            }, positions_before, len(db.open_positions()),
        )
        db.connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        savepoint_active = False
        return True, f"success_opened:{opened}"
    except Exception as exc:
        if savepoint_active:
            db.connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            savepoint_active = False
        record_rebalance_diagnostic(
            db, "equal_exposure", now_ts, rebalance_date, selected_long,
            selected_short, "internal_error", {
                "exception_type": type(exc).__name__, "message": str(exc),
            }, positions_before, len(db.open_positions()),
        )
        raise


def export_csv(path: Path, header: list[str], rows: Iterable[Iterable[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def render_equity_curve_svg(rows: list[sqlite3.Row], initial_equity: Decimal) -> str:
    """Create the human-readable SVG equity chart, following Trend Quality's report format."""
    data = [(int(r["snapshot_ts"]), float(Decimal(r["equity"]))) for r in rows]
    if not data:
        return ('<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="300" '
                'viewBox="0 0 1200 300"><rect width="100%" height="100%" fill="#fff"/>'
                '<text x="600" y="150" text-anchor="middle" font-family="Arial,sans-serif" '
                'font-size="24" fill="#555">Waiting for the first paper equity observation</text></svg>')

    left, right, top, bottom = 112.0, 1145.0, 92.0, 388.0
    values = [value for _, value in data] + [float(initial_equity)]
    low, high = min(values), max(values)
    span = max(high - low, abs(high) * 0.02, 0.01)
    low -= span * 0.12
    high += span * 0.12

    def x_at(i: int) -> float:
        return (left + right) / 2 if len(data) == 1 else left + (right-left) * i/(len(data)-1)

    def y_at(value: float) -> float:
        return bottom - (value-low)/(high-low)*(bottom-top)

    points = [(x_at(i), y_at(value)) for i, (_, value) in enumerate(data)]
    path = " ".join(f"{x:.2f},{y:.2f}" for x, y in points)
    first_ts, first_value = data[0]
    last_ts, last_value = data[-1]
    first_x, first_y = points[0]
    last_x, last_y = points[-1]
    initial_y = y_at(float(initial_equity))
    pieces = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="480" '
        'viewBox="0 0 1200 480" role="img" aria-labelledby="chart-title chart-desc">',
        '<title id="chart-title">Kalshi Sortino Paper Portfolio — Equity Curve</title>',
        f'<desc id="chart-desc">Paper NAV from {html.escape(iso_utc(first_ts))} '
        f'to {html.escape(iso_utc(last_ts))}; start equity {first_value:.6f} USD, '
        f'latest equity {last_value:.6f} USD; {len(data)} observations.</desc>',
        '<rect width="100%" height="100%" fill="#fff"/>',
        '<g font-family="Arial, sans-serif" fill="#222">',
        '<text x="600" y="34" font-size="25" font-weight="bold" text-anchor="middle">'
        'Kalshi Sortino Paper Portfolio — Equity Curve</text>',
        '<text x="600" y="61" font-size="16" fill="#666" text-anchor="middle">'
        'Five-minute target sampling · 62-return history gate · one long / one short · paper only</text>',
    ]
    for i in range(5):
        frac = i / 4
        value = high - (high-low)*frac
        y = top + (bottom-top)*frac
        pieces.extend([
            f'<line x1="{left:.0f}" y1="{y:.2f}" x2="{right:.0f}" y2="{y:.2f}" stroke="#e5e7eb"/>',
            f'<text x="{left-12:.0f}" y="{y+5:.2f}" text-anchor="end" font-size="15" fill="#555">'
            f'{value:,.4f} USD</text>',
        ])
    pieces.extend([
        f'<line x1="{left:.0f}" y1="{top:.0f}" x2="{left:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
        f'<line x1="{left:.0f}" y1="{bottom:.0f}" x2="{right:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
        f'<line x1="{left:.0f}" y1="{initial_y:.2f}" x2="{right:.0f}" y2="{initial_y:.2f}" '
        'stroke="#a66b12" stroke-width="1.6" stroke-dasharray="7 5"/>',
        f'<text x="{right-8:.0f}" y="{initial_y-9:.2f}" text-anchor="end" font-size="14" fill="#8a560e">'
        f'Initial capital: {initial_equity:.2f} USD</text>',
    ])
    if len(points) > 1:
        area = f"{first_x:.2f},{bottom:.0f} {path} {last_x:.2f},{bottom:.0f}"
        pieces.append(f'<polygon points="{area}" fill="#2563eb" opacity="0.10"/>')
        pieces.append(f'<polyline points="{path}" fill="none" stroke="#2563eb" stroke-width="3.2" '
                      'stroke-linejoin="round" stroke-linecap="round"/>')
    else:
        pieces.append(f'<circle cx="{first_x:.2f}" cy="{first_y:.2f}" r="5" fill="#2563eb"/>')
    pieces.extend([
        f'<circle cx="{first_x:.2f}" cy="{first_y:.2f}" r="4.5" fill="#2563eb"/>',
        f'<circle cx="{last_x:.2f}" cy="{last_y:.2f}" r="4.5" fill="#2563eb"/>',
        f'<text x="{left:.0f}" y="84" font-size="16" fill="#333">Start: {first_value:.4f} USD</text>',
        f'<text x="{right:.0f}" y="84" text-anchor="end" font-size="16" fill="#333">'
        f'Latest: {last_value:.4f} USD</text>',
    ])
    label_indexes = sorted(set((0, (len(data)-1)//2, len(data)-1)))
    for i in label_indexes:
        ts = data[i][0]
        x = x_at(i)
        anchor = "start" if i == 0 else "end" if i == len(data)-1 else "middle"
        date_label = datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")
        time_label = datetime.fromtimestamp(ts, UTC).strftime("%H:%M:%S UTC")
        pieces.append(f'<text x="{x:.2f}" y="432" text-anchor="{anchor}" font-size="16" '
                      f'font-weight="bold" fill="#444">{date_label}</text>')
        pieces.append(f'<text x="{x:.2f}" y="455" text-anchor="{anchor}" font-size="14" '
                      f'fill="#555">{time_label}</text>')
    pieces.extend([
        f'<text x="{right:.0f}" y="475" text-anchor="end" font-size="13" fill="#777">'
        f'{len(data):,} observations · one per successful workflow run · five-minute target schedule · USD</text>',
        '</g></svg>',
    ])
    return "".join(pieces)


def render_drawdown_curve_svg(rows: list[sqlite3.Row], initial_equity: Decimal) -> str:
    """Create a peak-to-trough drawdown chart from stored NAV marks."""
    peak = initial_equity
    data = []
    for row in rows:
        value = Decimal(row["equity"])
        peak = max(peak, value)
        dd = (value/peak - Decimal(1))*Decimal(100) if peak else Decimal(0)
        data.append((int(row["snapshot_ts"]), float(dd)))
    if not data:
        return ('<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="280" '
                'viewBox="0 0 1200 280"><rect width="100%" height="100%" fill="#fff"/>'
                '<text x="600" y="145" text-anchor="middle" font-family="Arial,sans-serif" '
                'font-size="22" fill="#555">No drawdown observations yet</text></svg>')

    left, right, top, bottom = 112.0, 1145.0, 72.0, 246.0
    worst = min(value for _, value in data)
    lower = min(worst * 1.12, -0.5)
    upper = 0.25

    def x_at(i: int) -> float:
        return (left+right)/2 if len(data) == 1 else left+(right-left)*i/(len(data)-1)

    def y_at(value: float) -> float:
        return bottom-(value-lower)/(upper-lower)*(bottom-top)

    points = [(x_at(i), y_at(value)) for i, (_, value) in enumerate(data)]
    path = " ".join(f"{x:.2f},{y:.2f}" for x,y in points)
    zero_y = y_at(0.0)
    pieces = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="320" '
        'viewBox="0 0 1200 320" role="img" aria-labelledby="dd-title dd-desc">',
        '<title id="dd-title">Kalshi Sortino Paper Portfolio — Drawdown</title>',
        f'<desc id="dd-desc">Maximum observed drawdown {worst:.3f}% across {len(data)} equity observations.</desc>',
        '<rect width="100%" height="100%" fill="#fff"/>',
        '<g font-family="Arial, sans-serif" fill="#222">',
        '<text x="600" y="30" font-size="22" font-weight="bold" text-anchor="middle">'
        'Kalshi Sortino Paper Portfolio — Drawdown</text>',
    ]
    for i in range(5):
        frac = i/4
        value = upper-(upper-lower)*frac
        y = top+(bottom-top)*frac
        pieces.extend([
            f'<line x1="{left:.0f}" y1="{y:.2f}" x2="{right:.0f}" y2="{y:.2f}" stroke="#e5e7eb"/>',
            f'<text x="{left-12:.0f}" y="{y+5:.2f}" text-anchor="end" font-size="14" fill="#555">'
            f'{value:.2f}%</text>',
        ])
    pieces.extend([
        f'<line x1="{left:.0f}" y1="{top:.0f}" x2="{left:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
        f'<line x1="{left:.0f}" y1="{bottom:.0f}" x2="{right:.0f}" y2="{bottom:.0f}" stroke="#666"/>',
    ])
    if len(points) > 1:
        area = f"{points[0][0]:.2f},{zero_y:.2f} {path} {points[-1][0]:.2f},{zero_y:.2f}"
        pieces.append(f'<polygon points="{area}" fill="#b91c1c" opacity="0.10"/>')
        pieces.append(f'<polyline points="{path}" fill="none" stroke="#b91c1c" stroke-width="2.8" '
                      'stroke-linejoin="round" stroke-linecap="round"/>')
    else:
        pieces.append(f'<circle cx="{points[0][0]:.2f}" cy="{points[0][1]:.2f}" r="4.5" fill="#b91c1c"/>')
    pieces.extend([
        f'<text x="{right:.0f}" y="290" text-anchor="end" font-size="14" fill="#666">'
        f'Maximum observed drawdown: {worst:.3f}% · {len(data):,} observations</text>',
        '</g></svg>',
    ])
    return "".join(pieces)


def export_reports(db: PaperDatabase, now_ts: int, catalogue_count: int,
                   perpetual_count: int, active_count: int, warnings: list[str]) -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    con = db.connection
    equity_rows = con.execute("""
        SELECT snapshot_ts,cash,unrealized_pnl,equity,long_exposure,short_exposure,net_exposure
        FROM equity_curve ORDER BY snapshot_ts
    """).fetchall()
    export_csv(REPORTS_DIR / "equity_curve.csv",
        ["timestamp_utc","cash_usd","unrealized_pnl_usd","equity_usd",
         "long_exposure_usd","short_exposure_usd","net_exposure_usd"],
        ([iso_utc(r["snapshot_ts"]),r["cash"],r["unrealized_pnl"],r["equity"],
          r["long_exposure"],r["short_exposure"],r["net_exposure"]] for r in equity_rows))
    initial_equity = Decimal(db.get_meta("initial_equity_usd", str(INITIAL_EQUITY)))
    (REPORTS_DIR / "equity_curve.svg").write_text(
        render_equity_curve_svg(equity_rows, initial_equity), encoding="utf-8"
    )
    (REPORTS_DIR / "drawdown_curve.svg").write_text(
        render_drawdown_curve_svg(equity_rows, initial_equity), encoding="utf-8"
    )

    trade_rows = con.execute("""
        SELECT event_ts,event,ticker,side,quantity,price,notional,pnl,position_id,note
        FROM trades ORDER BY event_ts,id
    """)
    export_csv(REPORTS_DIR / "trade_history.csv",
        ["timestamp_utc","event","ticker","side","quantity","price_usd","notional_usd",
         "pnl_usd","position_id","note"],
        ([iso_utc(r["event_ts"]),r["event"],r["ticker"],r["side"],r["quantity"],r["price"],
          r["notional"],r["pnl"],r["position_id"],r["note"]] for r in trade_rows))

    ranking_rows = con.execute("""
        SELECT rebalance_date,ticker,sortino,observations,rank,selected_side,
               history_start_ts,policy,available_observations
        FROM rankings WHERE ticker LIKE '%PERP'
        ORDER BY rebalance_date DESC,sortino DESC,ticker ASC
    """).fetchall()
    ranking_export = []
    previous_date = None
    rank_number = 0
    for r in ranking_rows:
        if r["rebalance_date"] != previous_date:
            previous_date = r["rebalance_date"]
            rank_number = 0
        rank_number += 1
        available_observations = int(r["available_observations"]) or int(r["observations"])
        ranking_export.append([
            r["rebalance_date"],r["ticker"],f'{r["sortino"]:.12g}',r["observations"],
            available_observations,r["policy"],rank_number,r["selected_side"],
            iso_utc(r["history_start_ts"])
        ])
    export_csv(REPORTS_DIR / "daily_rankings.csv",
        ["rebalance_date_utc","ticker","sortino_ratio","score_sample_observations",
         "available_daily_equivalent_return_observations","ranking_policy",
         "rank","selected_side","first_available_candle_utc"],
        ranking_export)

    diagnostic_rows = con.execute("""
        SELECT strategy_path,attempt_ts,rebalance_date,selected_long,selected_short,
               outcome,details,open_positions_before,open_positions_after
        FROM rebalance_diagnostics ORDER BY attempt_ts,strategy_path
    """).fetchall()
    export_csv(REPORTS_DIR / "rebalance_diagnostics.csv",
        ["strategy_path","attempt_utc","rebalance_date_utc","selected_long","selected_short",
         "outcome","details_json","open_positions_before","open_positions_after"],
        ([r["strategy_path"],iso_utc(r["attempt_ts"]),r["rebalance_date"],r["selected_long"],
          r["selected_short"],r["outcome"],r["details"],r["open_positions_before"],
          r["open_positions_after"]] for r in diagnostic_rows))

    market_rows = con.execute("""
        SELECT ticker,title,status,asset_class,expiration_ts,listing_ts,listing_ts_source,
               first_candle_ts,last_candle_ts,market_json FROM markets ORDER BY ticker
    """).fetchall()
    market_export = []
    history_gate_pass_count = 0
    for r in market_rows:
        raw_market = json.loads(r["market_json"])
        is_perp = market_is_perpetual(raw_market)
        return_observations = (
            len(daily_returns(db.candles(r["ticker"]), now_ts)) if is_perp else 0
        )
        if not is_perp:
            exclusion = (
                "non_perpetual_futures_ticker_class"
                if not str(r["ticker"]).upper().endswith("PERP")
                else "scheduled_expiry"
            )
            history_gate = "not_a_perpetual"
        elif return_observations < MIN_HISTORY_RETURNS:
            exclusion = f"insufficient_history:{return_observations}/{MIN_HISTORY_RETURNS}"
            history_gate = "insufficient_history"
        else:
            exclusion = ""
            history_gate = "history_gate_passed"
            history_gate_pass_count += 1
        market_export.append([
            r["ticker"],r["title"],r["status"],r["asset_class"],
            iso_utc(r["expiration_ts"]),iso_utc(r["listing_ts"]),r["listing_ts_source"],
            iso_utc(r["first_candle_ts"]),iso_utc(r["last_candle_ts"]),
            int(is_perp),exclusion,return_observations,MIN_HISTORY_RETURNS,history_gate
        ])
    export_csv(REPORTS_DIR / "market_universe.csv",
        ["ticker","title","status","asset_class","expiration_utc","listing_timestamp_utc",
         "listing_timestamp_source","first_daily_candle_utc","last_daily_candle_utc",
         "is_perpetual_contract","exclusion_reason","daily_equivalent_return_observations",
         "minimum_required_return_observations","sortino_history_gate"],
        market_export)

    previous_day = datetime.fromtimestamp(now_ts, UTC).date() - timedelta(days=1)
    day_start = epoch(datetime.combine(previous_day, datetime_time.min, tzinfo=UTC))
    snapshot_rows = con.execute("""
        SELECT ticker,bucket_ts,snapshot_ts,status,mark_price,mark_source,bid,ask,
               bid_size,ask_size,market_open FROM snapshots
        WHERE bucket_ts>=? AND bucket_ts<? ORDER BY bucket_ts,ticker
    """, (day_start, day_start + 86400)).fetchall()
    if snapshot_rows:
        path = REPORTS_DIR / f"snapshots_{previous_day.isoformat()}.csv.gz"
        # Yesterday's UTC bucket set is complete; write this archive once, not
        # on every five-minute invocation.
        if not path.exists():
            with gzip.open(path, "wt", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["ticker","bucket_utc","snapshot_utc","status","mark_price",
                                 "mark_source","bid","ask","bid_size","ask_size","market_open"])
                for r in snapshot_rows:
                    writer.writerow([r["ticker"],iso_utc(r["bucket_ts"]),iso_utc(r["snapshot_ts"]),
                        r["status"],r["mark_price"],r["mark_source"],r["bid"],r["ask"],
                        r["bid_size"],r["ask_size"],r["market_open"]])

    latest = equity_rows[-1] if equity_rows else None
    positions = db.open_positions()
    lines = [
        "# Kalshi Sortino Paper Simulation — STATUS", "",
        f"- Last report generated: {iso_utc(now_ts)}",
        f"- Last successful daily reset (UTC): {db.get_meta('last_rebalance_date','not yet completed')}",
        f"- Total margin markets in API catalogue: {catalogue_count}",
        f"- True no-expiry PERP contracts tracked: {perpetual_count}",
        f"- Non-perpetual futures excluded from ranking: {catalogue_count - perpetual_count}",
        f"- Active, non-halted PERP contracts: {active_count}",
        f"- PERP contracts passing the Sortino history gate: {history_gate_pass_count}",
        f"- Rolling Sortino lookback: latest {SORTINO_LOOKBACK_RETURNS} valid daily-equivalent return observations",
        f"- Minimum daily-equivalent return observations for ranking: {MIN_HISTORY_RETURNS}",
        f"- Positions selected per side: {POSITIONS_PER_SIDE}",
        f"- Current configured ranking policy (next eligible daily decision): {PORTFOLIO_POLICY}",
        f"- Policy used at last successful reset: {db.get_meta('last_rebalance_policy', 'not yet run under a recorded policy')}",
        f"- Rankable PERP markets at last reset: {sum(1 for r in ranking_rows if r['rebalance_date'] == db.get_meta('last_rebalance_date'))}",
        f"- Open paper positions: {len(positions)}",
        f"- Initial paper equity (USD): {db.get_meta('initial_equity_usd',str(INITIAL_EQUITY))}",
    ]
    latest_diagnostics = con.execute("""
        SELECT d.strategy_path,d.attempt_ts,d.selected_long,d.selected_short,d.outcome,d.details,
               d.open_positions_before,d.open_positions_after
        FROM rebalance_diagnostics d
        WHERE d.attempt_ts = (
            SELECT MAX(x.attempt_ts) FROM rebalance_diagnostics x
            WHERE x.strategy_path = d.strategy_path
        )
        ORDER BY d.strategy_path
    """).fetchall()
    lines += ["", "## Latest rebalance diagnostics", "",
              "| Strategy | Attempt UTC | Outcome | Selected long | Selected short | Open positions before → after | Details |",
              "|---|---|---|---|---|---:|---|"]
    lines.extend([
        f"| {r['strategy_path']} | {iso_utc(r['attempt_ts'])} | {r['outcome']} | "
        f"{r['selected_long'] or '—'} | {r['selected_short'] or '—'} | "
        f"{r['open_positions_before']} → {r['open_positions_after']} | {r['details']} |"
        for r in latest_diagnostics
    ] or ["| — | — | — | — | — | — | No rebalance attempt recorded |"])
    lines += ["", "[Full rebalance attempt history](rebalance_diagnostics.csv)"]

    if positions and db.get_meta("last_rebalance_policy") != PORTFOLIO_POLICY:
        lines.append(
            "- Existing positions predate the current rolling 63-return / one-per-side policy; "
            "they will be flattened at the next daily reset attempt when fresh exit marks are available."
        )
    if latest:
        current_equity = Decimal(latest["equity"])
        total_return_pct = (current_equity / initial_equity - Decimal(1)) * Decimal(100) if initial_equity else Decimal(0)
        running_peak = initial_equity
        maximum_drawdown_pct = Decimal(0)
        for row in equity_rows:
            observed = Decimal(row["equity"])
            running_peak = max(running_peak, observed)
            if running_peak > 0:
                maximum_drawdown_pct = min(
                    maximum_drawdown_pct,
                    (observed / running_peak - Decimal(1)) * Decimal(100),
                )
        lines += [
            f"- Latest marked equity (USD): {current_equity:.8f}",
            f"- Total return since initial capital: {total_return_pct:+.4f}%",
            f"- Cash (USD): {Decimal(latest['cash']):.8f}",
            f"- Unrealized P&L (USD): {Decimal(latest['unrealized_pnl']):+.8f}",
            f"- Long exposure (USD): {Decimal(latest['long_exposure']):.8f}",
            f"- Short exposure (USD): {Decimal(latest['short_exposure']):.8f}",
            f"- Net exposure (USD): {Decimal(latest['net_exposure']):+.8f}",
            f"- Maximum observed drawdown: {maximum_drawdown_pct:.4f}%",
            f"- Equity observations: {len(equity_rows)}",
            f"- Equity history start: {iso_utc(equity_rows[0]['snapshot_ts'])}",
            f"- Latest equity mark: {iso_utc(latest['snapshot_ts'])}",
        ]
    lines += [
        "",
        "## Equity curve",
        "",
        "![Kalshi Sortino paper equity curve](equity_curve.svg)",
        "",
        "[Full captured equity history](equity_curve.csv)",
        "",
        "## Drawdown",
        "",
        "![Kalshi Sortino paper drawdown](drawdown_curve.svg)",
        "",
    ]
    lines += ["", "## Current paper positions", "",
              "| Ticker | Side | Quantity | Entry price | Entry time (UTC) |",
              "|---|---:|---:|---:|---|"]
    lines.extend([
        f"| {p['ticker']} | {p['side']} | {p['quantity']} | {p['entry_price']} | {iso_utc(p['entry_ts'])} |"
        for p in positions
    ] or ["| — | — | — | — | — |"])
    lines += ["", "## Data-quality warnings", ""]
    lines.extend([f"- {w}" for w in warnings] or ["- None in the latest run."])
    lines += [
        "", "## History-coverage qualification", "",
        "The current public Perps API schema does not expose a per-market listing timestamp. "
        "The earliest returned candle is therefore a coverage boundary, not a verified listing date. "
        "This does not extend the Sortino sample: each score uses only the latest 63 valid "
        "daily-equivalent return observations, and older returns are excluded.",
        "", "Paper-only. This program does not submit orders.",
    ]
    (REPORTS_DIR / "STATUS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_once() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    now = now_utc()
    now_ts = epoch(now)
    bucket_ts = now_ts // SNAPSHOT_SECONDS * SNAPSHOT_SECONDS
    db = PaperDatabase(DB_PATH)
    client = KalshiPerpsClient()
    warnings: list[str] = []
    try:
        all_markets = client.list_markets()
        for market in all_markets:
            db.upsert_market(market)
        perpetual_markets = [m for m in all_markets if market_is_perpetual(m)]
        active_perpetuals = [m for m in perpetual_markets if market_is_active(m)]
        current: dict[str, dict[str, Any]] = {}
        snapshot_mark_count = 0
        for market in perpetual_markets:
            ticker = str(market.get("ticker", ""))
            if not ticker:
                continue
            mark, source = mark_from_market(market, now_ts)
            current[ticker] = {"market": market, "mark": mark, "mark_source": source}
            db.record_snapshot(ticker, bucket_ts, now_ts, market, mark, source)
            if mark is not None:
                snapshot_mark_count += 1

        warnings.extend(sync_historical_data(client, db, perpetual_markets, now_ts))
        funding_count = apply_new_funding(db)

        today_utc = now.date().isoformat()
        last_rebalance_date = db.get_meta("last_rebalance_date")
        did_rebalance = False
        if last_rebalance_date != today_utc and utc_rebalance_due(now):
            did_rebalance, status = perform_daily_rebalance(db, active_perpetuals, current, now)
        elif last_rebalance_date == today_utc:
            status = "already_rebalanced_today"
        else:
            status = f"waiting_for_{REBALANCE_UTC}_UTC"

        equity = db.equity_mark(current)
        db.record_equity(now_ts, equity)
        db.set_meta("last_run_ts", now_ts)
        db.set_meta("last_run_status", status)
        db.set_meta("last_catalogue_count", len(all_markets))
        db.set_meta("last_perpetual_count", len(perpetual_markets))
        db.set_meta("last_active_perpetual_count", len(active_perpetuals))
        db.set_meta("last_snapshot_mark_count", snapshot_mark_count)
        db.set_meta("last_funding_events_applied", funding_count)
        db.connection.commit()
        LOG.info(
            "run=%s catalogue=%d perpetual=%d active=%d marked=%d rankable=%s positions=%d "
            "equity=%s funding_events=%d reset=%s",
            iso_utc(now_ts), len(all_markets), len(perpetual_markets),
            len(active_perpetuals), snapshot_mark_count,
            db.get_meta("last_ranked_count", "n/a"), len(db.open_positions()),
            equity["equity"], funding_count, status,
        )
        # Refresh the human-readable ledger on every five-minute invocation,
        # not only at the daily reset. The workflow commits these files to main.
        export_reports(
            db, now_ts, len(all_markets), len(perpetual_markets),
            len(active_perpetuals), warnings,
        )
        return 0
    finally:
        client.close()
        db.close()


if __name__ == "__main__":
    raise SystemExit(run_once())
