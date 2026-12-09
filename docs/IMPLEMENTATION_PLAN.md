# Kalshi Sortino Paper Simulation — Current Strategy Implementation Plan

## Objective

Maintain a research-only, fully automated cross-sectional long/short paper portfolio using every qualifying no-expiry Kalshi Perps contract across all available asset classes. The portfolio ranks instruments by cumulative, lifetime-available-history Sortino and holds one long and one short. It never submits live orders or requires trading credentials.

## Strategy decisions

| Area | Rule |
|---|---|
| Instrument universe | Dynamically discover all instruments from Kalshi's dedicated `GET /margin/markets` catalogue. |
| Contract type | Include true no-expiry `PERP` contracts across every asset class. Exclude finite-expiry instruments and the `FUTURE` ticker class. |
| Active trading eligibility | Require the exchange status to be active, not halted, and the market to be open with a usable current mark at selection time. |
| History eligibility | At least **62 valid daily-equivalent return observations**. The first valid close does not itself constitute a return, so 62 returns normally require 63 usable daily closes. |
| Return construction | Completed 1-day candles; do not fill missing closes or treat missing data as zero. Normalize consecutive valid close gaps of 1–7 calendar days into geometric daily-equivalent returns. Omit longer gaps. |
| Sortino statistic | Zero daily minimum acceptable return; full available valid history for every eligible instrument. The 62-observation rule is an eligibility floor, not a rolling window. |
| Downside sample | Use the existing Sortino downside-deviation formula. This version does not impose an additional minimum-negative-observation threshold. |
| Selection | Exactly one long: highest Sortino among eligible, currently tradable instruments. Exactly one short: lowest Sortino among eligible, currently tradable instruments. |
| Portfolio sizing | 1.0x gross exposure: 50% of equity in the one long and 50% in the one short. No leverage. |
| Reset | Full close/reopen at the configured daily UTC reset. Preserve the current default of 14:30 UTC and retry on subsequent five-minute runs if a safe pair cannot be opened. |
| Funding | Apply each settled funding event once to each open position. Positive funding debits longs and credits shorts. |
| Execution | Long entry at ask / exit at bid; short entry at bid / exit at ask, subject to valid displayed size. Keep existing mark fallbacks and warnings. |
| Persistence | Keep SQLite state, idempotent candle/funding/snapshot handling, and GitHub Actions cache restoration. |
| Reporting | Publish full rankings for eligible assets, open positions, equity/drawdown curves, funding/trade ledgers, and a universe file showing history counts and 62-observation eligibility status. |
| Safety | Public market-data GET requests only. No account endpoints, live order endpoints, or trading credentials. |

## New-market lifecycle

1. Discover each newly listed no-expiry perpetual through the current full market catalogue. Do not hard-code the ticker universe or asset classes.
2. Persist the instrument and begin syncing all available daily history from the available API history window.
3. Include it in `market_universe.csv` immediately, with its current daily-equivalent return count and history-gate status.
4. Keep it out of the Sortino ranking until it has at least 62 valid daily-equivalent return observations and a finite Sortino value.
5. Once eligible, rank it alongside mature markets using all of its available valid history. No special new-listing bonus, penalty, or arbitrary asset-category filter is applied.
6. On the next successful daily reset, it can become the single long or short if it ranks at the relevant extreme and is currently tradable.

## Daily rebalance behavior

1. Refresh the dynamic market catalogue and current marks.
2. Synchronize historical candles under the existing six-hour history refresh interval; the decision uses only completed candles present in the database at the time of ranking.
3. Build the current eligible ranking using the 62-return floor and the full available history.
4. Filter candidates for active trading status, open session and valid current mark.
5. Select the highest-ranked candidate for the long and the lowest-ranked candidate for the short.
6. Close the prior portfolio first when reliable exit marks are available. This ensures positions opened under the former 20-observation / multi-position rule do not persist as if they passed the new strategy.
7. If no eligible tradable pair exists, remain flat and retry on the next five-minute run. Never substitute a one-sided portfolio.
8. Open one long and one short at approximately 50% of equity each. If either side cannot satisfy minimum-quantity or displayed-size constraints, reject the pair atomically and retry rather than opening one leg alone.
9. Record rankings, selection, trade events, funding and equity. Update the successful-reset date only after both positions open successfully.

## Reporting and audit requirements

- `STATUS.md` must display the 62-observation threshold, one position per side, full-history Sortino semantics, number of markets passing the history gate, and current open positions.
- `daily_rankings.csv` contains only instruments that pass history and Sortino validity gates, with actual observation count and selected side.
- `market_universe.csv` continues to show every tracked catalogue item and now exposes the number of daily-equivalent return observations and the history gate result for each perpetual, including newly listed instruments that are still building history.
- Keep existing equity and drawdown SVG charts, equity history, trade/funding ledgers and compressed snapshot history.
- Preserve the explicit caveat that the public Perps schema does not expose a verified per-market listing timestamp; first-candle coverage must not be mislabeled as exact listing age.

## Acceptance tests

1. An instrument with 61 valid daily-equivalent returns is excluded.
2. An instrument with exactly 62 valid returns is admitted.
3. An instrument with more than 62 observations is ranked using the full sample, not the most recent 62 observations.
4. Ranking selects exactly one highest-Sortino long and one lowest-Sortino short from the currently tradable eligible set.
5. One or zero tradable candidates produces no new one-sided position.
6. The prior portfolio is flattened at the reset before a new policy pair is opened, provided fresh exit marks are available.
7. Opening remains atomic: minimum-quantity, quote-depth or stale-mark failure on either leg must not leave the other leg open.
8. Each opened leg receives approximately 50% of equity; total target gross exposure remains 1.0x.
9. Existing tests for daily-equivalent gap normalization, missing data, universe filtering, funding sign/idempotency and SVG reporting continue to pass.
10. The GitHub Actions test workflow succeeds, and the repository remains paper-only.
