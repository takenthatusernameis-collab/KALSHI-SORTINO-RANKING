# Kalshi Perpetuals Lifetime Sortino — Live Paper Simulation

A research-only, long/short cross-sectional strategy for **Kalshi no-expiry perpetual markets**. This repository does not submit orders, authenticate to a trading account, or move money.

## Scope and instrument identity

The runner uses Kalshi's dedicated Perps (margin) API:

- REST base: `https://external-api.kalshi.com/trade-api/v2`
- Market catalogue: `GET /margin/markets`
- Daily historical bars: `GET /margin/markets/{ticker}/candlesticks?period_interval=1440`
- Settled funding history: `GET /margin/funding_rates/historical`

The API's margin-market catalogue is the instrument source of truth. Every returned no-expiry market is retained in the tracked universe, across all asset classes. A market with a non-null `expiration_ts` is excluded from the perpetual strategy (for example, products with a stated ten-year expiry are not perpetuals). New asset classes are not filtered out. Only markets whose current status is `active` and which are not flagged as halted are eligible for new positions. Inactive/expired/paused products remain visible in universe diagnostics.

The ordinary Kalshi prediction/event-contract API is deliberately not used.

## Strategy specification

- **Signal:** each instrument's cumulative available daily price-return history, beginning with its earliest returned daily candle.
- **Sortino:** arithmetic mean daily return above a 0% daily minimum acceptable return, divided by downside deviation. Downside deviation is `sqrt(mean(min(daily_return, 0)^2))` across the full return sample. A zero downside denominator is undefined and is not promoted to an artificial infinite score.
- **Daily returns:** consecutive completed 1-day candle closes only. Missing days are not filled with zero and non-consecutive bars are not treated as one-day returns.
- **History sufficiency:** at least 20 valid daily returns by default. This is a reliability gate, not a universe restriction; younger instruments continue to be recorded and become rankable once enough history exists.
- **Selection:** rank every eligible instrument by lifetime-available-history Sortino. Long the highest-ranked 10%; short the lowest-ranked 10%; at least one per side when at least two instruments are rankable. Equal number of long and short slots; equal dollar notional within each side.
- **Daily reset:** rebalance once per UTC calendar day, using only fully completed daily candles available before that day's UTC boundary. On the first scheduled run after UTC midnight, the process retries until the completed prior-day candle data is available.
- **Exposure:** 1.0x gross notional (50% long / 50% short of equity), no leverage.
- **Funding:** settled historical funding events are applied to open paper positions when observed. Positive funding means longs pay shorts; funding is not assumed to be on a universal schedule. Funding is accounted for in paper P&L, separately from the price-only Sortino ranking.
- **Paper execution:** long entries cross the displayed ask and long exits cross the bid; short entries cross the bid and exits cross the ask. A valid displayed size is required for a quote to be used. When a quote is unavailable, the current mark is used and the report labels the fallback. No exchange fee is invented; fee assumption is zero until a verified applicable fee schedule is configured.
- **Five-minute snapshots:** GitHub Actions runs every five minutes. Each snapshot stores market mark, bid/ask when valid, status, timestamp, and portfolio equity/exposures. GitHub-hosted runner timing is best-effort, not a guaranteed exchange-grade clock.

### Critical lifetime-history qualification

Kalshi's public Perps market schema does **not** publish a per-market creation/listing timestamp. It does publish the market ticker, status, expiry, mark/quote fields and other market metadata. The public Perps launch began in June 2026; history requests therefore start at the start of June 2026 and store the earliest returned daily candle for each market.

Consequently, this implementation labels the signal **lifetime available-history Sortino** and records `history_start_ts`. It does not claim the first returned candle is the exact market listing instant. Where a future API response supplies a documented listing/creation timestamp, that timestamp is preserved, but the code does not invent one. If exact listing-time history is a hard requirement, that data-field limitation must be resolved before claiming an exact since-listing result.

The ranking is based on daily traded-price closes. Days with no valid close are missing observations, not synthetic returns. The first valid close establishes the return base and does not itself count as a return.

## Data quality and safety

- All API reads are public market-data GET requests. No API key, trading credential or order endpoint is used.
- Markets with an expiry are not called perpetuals.
- Empty/missing historical prices are never converted to zero.
- Duplicate daily bars, snapshots, funding events and funding applications are protected by database primary/unique keys.
- Funding cash flows are applied once per open paper-position/funding-event pair.
- The app uses decimal arithmetic for price, quantity, funding and paper P&L.
- UTC timestamps are persisted. Funding settlement timestamps are parsed from the exchange response.
- Data collection failures are surfaced in the workflow logs and do not silently create new positions.
- The database is stored in the Actions cache between runs; daily CSV/Markdown reports are committed to this repository as a durable human-readable ledger. The cache is a convenience layer, not a permanent database service.

## Run locally

Requires Python 3.12+.

```bash
python -m pip install -r requirements.txt
python sortino_paper.py
python -m unittest discover -s tests -v
```

Useful environment variables:

| Variable | Default | Meaning |
|---|---:|---|
| `PAPER_INITIAL_EQUITY_USD` | `1000` | Initial simulated equity in USD |
| `PAPER_MIN_HISTORY_RETURNS` | `20` | Minimum daily return observations to rank |
| `PAPER_TAIL_FRACTION` | `0.10` | Fraction selected from each end of the ranking |
| `PAPER_DB_PATH` | `state/kalshi_sortino.sqlite3` | Local SQLite state path |
| `KALSHI_API_BASE` | production Perps API | Override only for a compatible API environment |

## Outputs

Created under `reports/` after a successful daily rebalance:

- `STATUS.md` — last successful run, catalogue coverage, active perpetual count, ranked count, portfolio, equity and data-quality notes.
- `equity_curve.csv` — five-minute marked equity history.
- `trade_history.csv` — position opens/closes and funding cash flows.
- `daily_rankings.csv` — every ranked ticker, Sortino, sample size, rank and selected side.
- `market_universe.csv` — tracked markets, expiry/status and history coverage.
- `snapshots_YYYY-MM-DD.csv.gz` — complete five-minute market snapshot history for each completed UTC day.

The SQLite database is the operational state. It is not committed on every five-minute invocation; GitHub Actions cache restores/saves it for the next run. Reports are committed only when daily output changes.

## GitHub Actions

`.github/workflows/paper-simulation.yml` schedules the runner every five minutes and supports manual dispatch. The workflow has a concurrency lock to prevent overlapping state updates, runs the test suite, restores/saves SQLite state, and commits report changes to `main`.

A scheduled workflow can be delayed by GitHub Actions capacity. This is a best-effort five-minute collection cadence, not a hard real-time SLA.

## References

- [Kalshi Perpetual Futures product and trading-hour overview](https://kalshi.com/perpetuals/learn)
- [Kalshi historical funding rates](https://kalshi.com/perpetuals/learn/historical-funding-rates)
- [Kalshi funding mechanics](https://help.kalshi.com/en/articles/15357613-how-funding-works)
- [Perps REST API schema](https://github.com/TexasCoding/kalshi-python-sdk/blob/main/specs/perps_openapi.yaml)
