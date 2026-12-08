# Refined execution prompt and implementation plan

## Final refined prompt

> Build a public, research-only live paper simulation in the repository takenthatusernameis-collab/KALSHI-SORTINO-RANKING using Kalshi's dedicated Perps (margin) API.
>
> Discover the complete no-expiry perpetual-contract universe from Kalshi's market catalogue. Track every asset class; do not impose an arbitrary crypto-only, equity-only, market-cap, or ticker allowlist. Exclude instruments with a scheduled expiry because they are not perpetuals. Keep inactive, halted and session-closed markets visible in data-quality diagnostics, but only allow currently active, non-halted and open markets to receive new paper positions.
>
> For each contract, retrieve the full available daily price history starting at the Perps launch window and calculate its lifetime-available-history Sortino ratio from daily-equivalent price returns, using a zero minimum acceptable return. Rank the highest ratios for longs and the lowest ratios for shorts. Do not invent missing observations, listing dates, zero returns, or infinite Sortino scores. Require a minimum sample and document all history gaps and coverage limitations.
>
> Run the data collector every five minutes and store a timestamped mark/quote snapshot for the full eligible universe. Once per UTC date, close and reopen the portfolio using only completed history available at the reset. Select the highest-ranked 10% long and lowest-ranked 10% short, with at least one instrument per side where possible. Maintain 1x gross exposure, 50% long and 50% short, with equal dollar notional within each side. Apply actual settled funding events to open paper positions exactly once. Model crossing the bid/ask where available, and clearly label mark-price fallbacks and unmodeled fees.
>
> Use persistent, restart-safe storage and human-readable equity, drawdown, ranking, trade, funding, universe and snapshot ledgers. Add deterministic unit tests for Sortino math, daily-calendar gaps, universe filtering, funding signs/idempotency and balanced position opening. Configure the GitHub Actions schedule at five-minute intervals. Never send live orders or require trading credentials.

## Decisions fixed for this implementation

| Concern | Decision |
|---|---|
| Exchange data surface | Kalshi Perps REST API under /margin; no event-market endpoints |
| Universe | Every no-expiry `PERP` ticker, any asset class |
| Exclusion | `FUTURE` ticker class or non-null expiration_ts; active status and no halt required for new positions |
| History floor | 2026-06-01 UTC, the start of the documented June 2026 Perps launch month |
| Listing-time semantics | Use the earliest returned daily candle; do not mislabel it as a verified listing timestamp |
| Return frequency | 1-day candlesticks; multi-day close gaps up to 7 days converted to geometric daily-equivalent returns |
| Sortino MAR | 0% per day |
| Downside deviation | RMS of negative daily excess returns across the entire sample |
| Minimum observations | 20 valid daily-equivalent returns |
| Tail selection | Top 10% long; bottom 10% short |
| Portfolio sizing | 1x gross; half long and half short; equal USD slots on each side |
| Daily reset | 14:30 UTC, once per UTC date |
| Snapshot cadence | GitHub Actions cron every five minutes |
| Funding | Apply settled exchange funding on open paper positions; positive rate debits longs and credits shorts |
| Execution proxy | Cross bid/ask when size is available; otherwise mark fallback is explicitly recorded |
| Fees | Zero until a verified applicable schedule is configured; do not present output as net-of-fee |
| Persistence | SQLite restored/saved through Actions cache; daily outputs and compressed 5-minute snapshots committed to main |
| Credentials | No trading credentials; read-only public market data only |

## API and data safeguards

1. **Market list:** GET /margin/markets is a non-paginated Perps catalogue. The application stores the whole response and classifies expiry explicitly.
2. **Daily candles:** GET /margin/markets/{ticker}/candlesticks with period_interval=1440; missing close values remain missing. The first valid close sets the base and is not itself a return.
3. **History coverage:** current schema has no documented per-market listing timestamp. Reports include the first available candle separately from listing time. Exact since-listing ranking cannot be certified until Kalshi exposes that field or an equivalent authoritative history source.
4. **Funding:** GET /margin/funding_rates/historical is used for settled events. Apply each event once per open position; positive rates debit longs and credit shorts. Do not infer settlement intervals from a single asset's schedule.
5. **Current marks:** prefer fresh liquidation/settlement mark fields, then a size-validated bid/ask midpoint. Ignore zero-size quotes and documented no-ask sentinels.
6. **Contract eligibility:** expiration_ts excludes finite-expiry instruments even if marketed beside perps. No symbol/category list limits the universe.
7. **Restart safety:** SQLite uniqueness constraints prevent duplicate candle, funding, snapshot and funding-application records. Serialize workflow runs with a concurrency group.

## Acceptance checks

- Repository visibility is public and the code lives on main.
- Unit tests pass before the scheduled simulation runs.
- The API catalogue is fetched without pagination and all no-expiry instruments appear in the universe report.
- `PERP` versus `FUTURE` classification and finite-expiry exclusion are covered by tests.
- At each daily reset the stored rankings cover every rankable active/no-halt market; selected side labels match the high/low tails.
- An incomplete or one-sided book is not accepted.
- Funding sign and exactly-once processing are tested.
- Five-minute snapshot records are deduplicated by ticker/time bucket.
- The simulation remains paper-only: no order-creation or account-writing API is called.
- The output visibly states that first-candle coverage is a proxy where exact listing time is unavailable.
