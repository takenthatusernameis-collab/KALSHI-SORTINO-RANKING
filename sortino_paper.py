from __future__ import annotations

import csv
import gzip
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
MIN_HISTORY_RETURNS = int(os.getenv("PAPER_MIN_HISTORY_RETURNS", "20"))
TAIL_FRACTION = Decimal(os.getenv("PAPER_TAIL_FRACTION", "0.10"))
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
        """)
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
            self.connection.commit()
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
                INSERT INTO rankings(rebalance_date,ticker,sortino,observations,rank,selected_side,history_start_ts)
                VALUES(?,?,?,?,?,?,?)
            """, (
                rebalance_date, ticker, item["sortino"], item["observations"], rank, side,
                item.get("history_start_ts"),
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
                             action: str) -> tuple[Decimal | None, str]:
    bid, ask, _, _ = valid_quotes(market)
    mark, source = mark_from_market(market, epoch(now_utc()))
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


def close_all_positions(db: PaperDatabase, current: dict[str, dict[str, Any]],
                         now_ts: int) -> bool:
    positions = db.open_positions()
    cash = db.cash()
    closing: list[tuple[sqlite3.Row, Decimal, str, Decimal]] = []
    for position in positions:
        info = current.get(position["ticker"], {})
        market = info.get("market")
        if market is None:
            snap = db.latest_snapshot(position["ticker"])
            if not snap or snap["mark_price"] is None or now_ts - int(snap["snapshot_ts"]) > MARK_MAX_AGE_SECONDS:
                LOG.warning("Cannot safely close %s: no fresh mark", position["ticker"])
                return False
            market = {
                "bid": snap["bid"], "ask": snap["ask"],
                "bid_size_fp": snap["bid_size"], "ask_size_fp": snap["ask_size"],
                "liquidation_mark_price": {
                    "price": snap["mark_price"], "ts_ms": int(snap["snapshot_ts"]) * 1000,
                },
            }
        price, source = position_execution_price(market, position["side"], "close")
        if price is None or price <= 0:
            LOG.warning("Cannot safely close %s: no executable/mark price", position["ticker"])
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
    return True


def choose_ranked(ranked: list[dict[str, Any]], fraction: Decimal,
                  current: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    tradable = [
        item for item in ranked
        if item["ticker"] in current
        and current[item["ticker"]].get("mark") is not None
        and market_is_open_now(current[item["ticker"]]["market"])
    ]
    if len(tradable) < 2:
        return [], []
    count = max(1, int(Decimal(len(tradable)) * fraction))
    count = min(count, len(tradable) // 2)
    if count < 1:
        return [], []
    return tradable[:count], list(reversed(tradable[-count:]))


def open_positions(db: PaperDatabase, longs: list[dict[str, Any]],
                   shorts: list[dict[str, Any]], current: dict[str, dict[str, Any]],
                   now_ts: int, rebalance_date: str) -> int:
    equity = db.cash()
    if equity <= 0 or not longs or not shorts:
        return 0

    def prepare(items: list[dict[str, Any]], side: str) -> list[tuple[str, Decimal, str]]:
        prepared: list[tuple[str, Decimal, str]] = []
        for item in items:
            ticker = item["ticker"]
            market = current[ticker]["market"]
            price, source = position_execution_price(market, side, "open")
            if price is None or price <= 0:
                continue
            quantity = (equity / Decimal(2) / Decimal(len(items))) / price
            minimum = positive_decimal(market.get("minimum_quantity_fp", market.get("minimum_quantity"))) or Decimal(0)
            if not bool(market.get("fractional_trading_enabled", False)):
                quantity = quantity.to_integral_value(rounding=ROUND_DOWN)
            else:
                quantity = quantity.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
            if quantity <= 0 or quantity < minimum:
                continue
            bid, ask, bid_size, ask_size = valid_quotes(market)
            quote = ask if side == "long" else bid
            quote_size = ask_size if side == "long" else bid_size
            if quote is not None and quote_size is not None and quantity > quote_size:
                continue
            prepared.append((ticker, quantity, source))
        return prepared

    long_prepared = prepare(longs, "long")
    short_prepared = prepare(shorts, "short")
    if not long_prepared or not short_prepared:
        return 0
    # Redistribute each half of equity equally over the actually executable slots.
    opened = 0
    for side, prepared in (("long", long_prepared), ("short", short_prepared)):
        per_slot = equity / Decimal(2) / Decimal(len(prepared))
        for ticker, _, source in prepared:
            price, source = position_execution_price(current[ticker]["market"], side, "open")
            if price is None or price <= 0:
                continue
            quantity = per_slot / price
            market = current[ticker]["market"]
            minimum = positive_decimal(market.get("minimum_quantity_fp", market.get("minimum_quantity"))) or Decimal(0)
            if not bool(market.get("fractional_trading_enabled", False)):
                quantity = quantity.to_integral_value(rounding=ROUND_DOWN)
            else:
                quantity = quantity.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
            if quantity <= 0 or quantity < minimum:
                continue
            cursor = db.connection.execute("""
                INSERT INTO positions(ticker,side,quantity,entry_price,entry_ts,rebalance_date,
                    is_open,funding_pnl,entry_source)
                VALUES(?,?,?,?,?,?,1,'0',?)
            """, (ticker, side, str(quantity), str(price), now_ts, rebalance_date, source))
            position_id = int(cursor.lastrowid)
            db.append_trade(now_ts, "OPEN", ticker, side, quantity, price, Decimal(0), position_id, source)
            opened += 1
    return opened


def build_rankings(db: PaperDatabase, active_perpetuals: list[dict[str, Any]],
                   cutoff_ts: int) -> list[dict[str, Any]]:
    ranked: list[dict[str, Any]] = []
    for market in active_perpetuals:
        ticker = str(market.get("ticker", ""))
        if not ticker:
            continue
        returns = daily_returns(db.candles(ticker), cutoff_ts)
        if len(returns) < MIN_HISTORY_RETURNS:
            continue
        score = sortino_ratio(returns, mar=0.0)
        if score is None or not math.isfinite(score):
            continue
        row = db.market_row(ticker)
        ranked.append({
            "ticker": ticker, "sortino": score, "observations": len(returns),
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


def perform_daily_rebalance(db: PaperDatabase, active_perpetuals: list[dict[str, Any]],
                             current: dict[str, dict[str, Any]], now: datetime) -> tuple[bool, str]:
    rebalance_date = now.astimezone(UTC).date().isoformat()
    if db.get_meta("last_rebalance_date") == rebalance_date:
        return False, "already_rebalanced_today"
    if not utc_rebalance_due(now):
        return False, "before_daily_reset_time"
    now_ts = epoch(now)
    ranked = build_rankings(db, active_perpetuals, now_ts)
    if len(ranked) < 2:
        return False, f"insufficient_rankable_markets:{len(ranked)}"
    longs, shorts = choose_ranked(ranked, TAIL_FRACTION, current)
    if not longs or not shorts:
        return False, "insufficient_open_markets_for_both_sides"
    if not close_all_positions(db, current, now_ts):
        return False, "close_blocked_by_missing_fresh_marks"
    opened = open_positions(db, longs, shorts, current, now_ts, rebalance_date)
    if opened < 2:
        close_all_positions(db, current, now_ts)
        return False, f"insufficient_positions_opened:{opened}"
    long_set = {item["ticker"] for item in longs}
    short_set = {item["ticker"] for item in shorts}
    db.store_rankings(rebalance_date, ranked, long_set, short_set)
    db.set_meta("last_rebalance_date", rebalance_date)
    db.set_meta("last_rebalance_ts", now_ts)
    db.set_meta("last_ranked_count", len(ranked))
    db.set_meta("last_longs", ",".join(sorted(long_set)))
    db.set_meta("last_shorts", ",".join(sorted(short_set)))
    return True, f"success_opened:{opened}"


def export_csv(path: Path, header: list[str], rows: Iterable[Iterable[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def export_reports(db: PaperDatabase, now_ts: int, catalogue_count: int,
                   perpetual_count: int, active_count: int, warnings: list[str]) -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    con = db.connection
    equity_rows = con.execute("""
        SELECT snapshot_ts,cash,unrealized_pnl,equity,long_exposure,short_exposure,net_exposure
        FROM equity_curve ORDER BY snapshot_ts
    """)
    export_csv(REPORTS_DIR / "equity_curve.csv",
        ["timestamp_utc","cash_usd","unrealized_pnl_usd","equity_usd",
         "long_exposure_usd","short_exposure_usd","net_exposure_usd"],
        ([iso_utc(r["snapshot_ts"]),r["cash"],r["unrealized_pnl"],r["equity"],
          r["long_exposure"],r["short_exposure"],r["net_exposure"]] for r in equity_rows))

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
        SELECT rebalance_date,ticker,sortino,observations,rank,selected_side,history_start_ts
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
        ranking_export.append([
            r["rebalance_date"],r["ticker"],f'{r["sortino"]:.12g}',r["observations"],
            rank_number,r["selected_side"],iso_utc(r["history_start_ts"])
        ])
    export_csv(REPORTS_DIR / "daily_rankings.csv",
        ["rebalance_date_utc","ticker","lifetime_available_history_sortino",
         "daily_return_observations","rank","selected_side","history_start_utc"],
        ranking_export)

    market_rows = con.execute("""
        SELECT ticker,title,status,asset_class,expiration_ts,listing_ts,listing_ts_source,
               first_candle_ts,last_candle_ts,market_json FROM markets ORDER BY ticker
    """).fetchall()
    market_export = []
    for r in market_rows:
        raw_market = json.loads(r["market_json"])
        is_perp = market_is_perpetual(raw_market)
        if is_perp:
            exclusion = ""
        elif not str(r["ticker"]).upper().endswith("PERP"):
            exclusion = "non_perpetual_futures_ticker_class"
        else:
            exclusion = "scheduled_expiry"
        market_export.append([
            r["ticker"],r["title"],r["status"],r["asset_class"],
            iso_utc(r["expiration_ts"]),iso_utc(r["listing_ts"]),r["listing_ts_source"],
            iso_utc(r["first_candle_ts"]),iso_utc(r["last_candle_ts"]),
            int(is_perp),exclusion
        ])
    export_csv(REPORTS_DIR / "market_universe.csv",
        ["ticker","title","status","asset_class","expiration_utc","listing_timestamp_utc",
         "listing_timestamp_source","first_daily_candle_utc","last_daily_candle_utc",
         "is_perpetual_contract","exclusion_reason"],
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
        with gzip.open(path, "wt", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["ticker","bucket_utc","snapshot_utc","status","mark_price",
                             "mark_source","bid","ask","bid_size","ask_size","market_open"])
            for r in snapshot_rows:
                writer.writerow([r["ticker"],iso_utc(r["bucket_ts"]),iso_utc(r["snapshot_ts"]),
                    r["status"],r["mark_price"],r["mark_source"],r["bid"],r["ask"],
                    r["bid_size"],r["ask_size"],r["market_open"]])

    latest = con.execute("SELECT * FROM equity_curve ORDER BY snapshot_ts DESC LIMIT 1").fetchone()
    positions = db.open_positions()
    lines = [
        "# Kalshi Sortino Paper Simulation — STATUS", "",
        f"- Last report generated: {iso_utc(now_ts)}",
        f"- Last successful daily reset (UTC): {db.get_meta('last_rebalance_date','not yet completed')}",
        f"- Total margin markets in API catalogue: {catalogue_count}",
        f"- True no-expiry PERP contracts tracked: {perpetual_count}",
        f"- Non-perpetual futures excluded from ranking: {catalogue_count - perpetual_count}",
        f"- Active, non-halted PERP contracts: {active_count}",
        f"- Rankable PERP markets at last reset: {sum(1 for r in ranking_rows if r['rebalance_date'] == db.get_meta('last_rebalance_date'))}",
        f"- Open paper positions: {len(positions)}",
        f"- Initial paper equity (USD): {db.get_meta('initial_equity_usd',str(INITIAL_EQUITY))}",
    ]
    if latest:
        lines += [
            f"- Latest marked equity (USD): {latest['equity']}",
            f"- Cash (USD): {latest['cash']}",
            f"- Unrealized P&L (USD): {latest['unrealized_pnl']}",
            f"- Long exposure (USD): {latest['long_exposure']}",
            f"- Short exposure (USD): {latest['short_exposure']}",
            f"- Net exposure (USD): {latest['net_exposure']}",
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
        "", "## Lifetime-history qualification", "",
        "The current public Perps API schema does not expose a per-market listing timestamp. "
        "Sortino therefore uses the earliest available daily candle and is labeled **lifetime "
        "available-history Sortino**, not a verified exact since-listing statistic. See README.",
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
        export_on_push = os.getenv("EXPORT_REPORTS_ON_PUSH", "").lower() == "true"
        if did_rebalance or export_on_push:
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
