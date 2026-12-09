# Kalshi Perpetuals Lifetime Sortino — Live Paper Simulation

A research-only, cross-sectional long/short strategy for Kalshi **no-expiry perpetual markets**. This repository does not submit orders, authenticate to a trading account, or move money.

## Comprehensive implementation plan and resolved scope

1. **Instrument discovery:** use the dedicated Kalshi Perps margin-market catalogue, not the binary prediction/event-market API. Retain every true `PERP` ticker across all asset classes; exclude rolling/dated instruments in the `FUTURE` ticker class, even where the catalogue omits `expiration_ts`. Continue listing all catalogue instruments in diagnostics, but only active, non-halted `PERP` contracts can enter a paper portfolio.
2. **History:** collect daily candlesticks from the Perps launch window (June 2026) and retain the earliest returned candle, observed history coverage, and any listing timestamp explicitly supplied by the API.
3. **Signal:** calculate daily-equivalent price returns and a lifetime-available-history Sortino ratio, with a zero daily minimum acceptable return. Rank the strongest long and weakest short using information available at the reset.
4. **Paper portfolio:** 1x gross notional, 50% long and 50% short, equal dollar allocation within each side, and full daily close/reopen. Apply actual settled funding events to open paper positions.
5. **Operations and audit:** collect five-minute snapshots; persist holdings, marks, funding, trades, rankings and equity; run deterministic unit tests; export daily human-readable reports and a compressed five-minute snapshot ledger.

## Scope and instrument identity

The runner uses Kalshi's dedicated Perps (margin) API:

- REST base: `https://external-api.kalshi.com/trade-api/v2`
- Market catalogue: `GET /margin/markets`
- Daily historical bars: `GET /margin/markets/{ticker}/candlesticks?period_interval=1440`
- Settled funding history: `GET /margin/funding_rates/historical`

The Perps market catalogue is the instrument source of truth. All no-expiry markets are tracked, regardless of `asset_class`; newly added classes are not filtered out. Any market with a non-null `expiration_ts` is excluded from the perpetual strategy (for example, products with a stated ten-year expiry are not perpetuals). Only `active`, non-halted contracts with current trading hours open are eligible for new positions. The ordinary Kalshi prediction/event-contract API is deliberately not used.

The market catalogue is non-paginated. The workflow refreshes it at every five-minute invocation.

## Sortino and ranking rules

- **Return series:** completed daily candlestick trade closes. Missing/no-trade closes are not converted to zero and are not forward-filled. When consecutive valid daily closes are separated by a weekend/holiday closure, the close-to-close return is converted to a geometric per-calendar-day equivalent. Gaps longer than seven days are excluded as possible data discontinuities.
- **Sortino:** arithmetic mean daily return above a 0% daily minimum acceptable return divided by downside deviation. Downside deviation is `sqrt(mean(min(daily_return, 0)^2))` across the full return sample.
- A zero downside denominator is undefined and is not promoted to an artificial infinite score.
- At least 20 valid daily-equivalent return observations are required by default. This is a history-sufficiency gate, not a symbol/asset-class restriction; younger contracts remain in the universe and become rankable when enough data exists.
- At every daily reset, every eligible market is ranked by its available-history Sortino. The highest-ranked 10% are selected long and the lowest-ranked 10% short; at least one per side when at least two instruments are eligible. Long and short sides each receive 50% of equity, allocated equally across executable slots.
- Only completed candle data returned by the exchange at decision time is used. A market that is closed at the reset is not opened merely to satisfy the rank.

### Critical lifetime-history qualification

The current public Perps market schema does **not** publish a per-market creation/listing timestamp. It exposes the ticker, status, expiry, mark/quote fields and other market metadata, but not a verified listing instant. Kalshi's product documentation says Perps began trading in June 2026, so collection begins on June 1, 2026 and records each instrument's earliest returned candle.

Accordingly, the implemented signal is correctly labeled **lifetime available-history Sortino**. It is not claimed to be an exact since-listing statistic unless a documented per-market listing timestamp becomes available. The first returned candle is not silently treated as a verified listing timestamp. This limitation is stored in the coverage metadata and visible in the report.

## Paper portfolio and execution assumptions

- **Reset:** one full rebalance per UTC calendar date at 14:30 UTC by default (configurable via `PAPER_REBALANCE_UTC_TIME`). This provides time for daily bars to complete and, on weekdays, generally coincides with the active session for the listed stock/commodity products. The engine retries on subsequent five-minute runs if it cannot create both sides safely.
- **Exposure:** 1.0x gross notional, no leverage. Long exposure targets 50% of equity and short exposure targets 50%.
- **Entry/exit:** longs enter at displayed ask and exit at bid; shorts enter at bid and exit at ask. Displayed sizes are checked. When a valid quote is unavailable, the current mark is used and the report labels the fallback.
- **Funding:** actual settled historical funding events are applied once per open position/event. Positive funding means longs pay shorts. Asset funding schedules vary, so the engine uses exchange timestamps rather than assuming a universal settlement interval.
- **Fees:** no unverified fee schedule is invented; simulated exchange fees are zero by default and must be configured from a verified applicable schedule before interpreting results as net-of-fee performance.
- **Paper capital:** initial equity defaults to USD 1,000 and can be changed through `PAPER_INITIAL_EQUITY_USD`.

## Data quality and operational safety

- Public market-data GET requests only. No API key, trading credential or order endpoint is used.
- Expiring instruments, halted markets, stale marks, missing price data and insufficient history are not silently treated as valid signals.
- Decimal arithmetic is used for prices, quantities, funding and paper P&L.
- Daily bars, funding events and five-minute snapshots have database uniqueness keys to prevent duplicate processing.
- Funding payments are applied once per open-position/funding-event pair.
- The SQLite operational database is persisted between GitHub Actions runs through the Actions cache. Daily CSV/Markdown reports and compressed daily snapshot files are committed to `main` as a human-readable ledger. The cache is a persistence aid, not a permanent database service.
- GitHub Actions scheduling is best-effort; the cadence is not a real-time guarantee.

## Run locally

Requires Python 3.12+.

```bash
python -m pip install -r requirements.txt
python runner.py
python -m unittest discover -s tests -v
```

| Variable | Default | Meaning |
|---|---:|---|
| `PAPER_INITIAL_EQUITY_USD` | `1000` | Initial simulated equity in USD |
| `PAPER_MIN_HISTORY_RETURNS` | `20` | Minimum daily-equivalent return observations |
| `PAPER_TAIL_FRACTION` | `0.10` | Fraction selected from each end of the ranking |
| `PAPER_REBALANCE_UTC_TIME` | `14:30` | Daily reset time in UTC |
| `PAPER_DB_PATH` | `state/kalshi_sortino.sqlite3` | Local SQLite state path |
| `KALSHI_API_BASE` | Production Perps API | API base override for compatible environments |

## Live paper performance

The status page and chart files are refreshed on every successful five-minute workflow invocation. GitHub-hosted cron timing is best-effort, not a hard real-time guarantee.

![Kalshi Sortino live paper equity curve](reports/equity_curve.svg)

![Kalshi Sortino live paper drawdown](reports/drawdown_curve.svg)

See [live paper status](reports/STATUS.md) and [full captured equity history](reports/equity_curve.csv).

## Outputs

Created or refreshed under `reports/` on every successful five-minute workflow run:

- `STATUS.md` — current paper NAV, return, maximum observed drawdown, exposures, positions and data-quality notes, with embedded SVG charts.
- `equity_curve.svg` — human-readable NAV chart with initial-capital reference line and labeled start/latest values.
- `drawdown_curve.svg` — peak-to-trough drawdown chart.
- `equity_curve.csv` — complete timestamped NAV history, with one mark per successful workflow invocation (five-minute target schedule).
- `trade_history.csv` — paper position opens/closes and funding cash flows.
- `daily_rankings.csv` — ranked tickers, Sortino, sample size, rank and selected side.
- `market_universe.csv` — tracked markets, expiry/status and history coverage.
- `snapshots_YYYY-MM-DD.csv.gz` — compressed five-minute snapshot history for the previous completed UTC day.

## GitHub Actions

`.github/workflows/paper-simulation.yml` schedules the runner every five minutes and supports manual dispatch. The workflow uses a concurrency lock, restores/saves SQLite state, runs the test suite, and commits report changes to `main`.

## References

- [Kalshi Perpetual Futures product and trading-hour overview](https://kalshi.com/perpetuals/learn)
- [Kalshi historical funding rates](https://kalshi.com/perpetuals/learn/historical-funding-rates)
- [Kalshi funding mechanics](https://help.kalshi.com/en/articles/15357613-how-funding-works)
- [Perps REST API schema](https://github.com/TexasCoding/kalshi-python-sdk/blob/main/specs/perps_openapi.yaml)
