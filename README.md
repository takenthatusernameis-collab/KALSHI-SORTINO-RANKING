# Kalshi Perpetuals Rolling 63-Return Sortino — Live Paper Simulation

A research-only, cross-sectional long/short strategy for Kalshi **no-expiry perpetual markets**. This repository does not submit orders, authenticate to a trading account, or move money.

## Comprehensive implementation plan and resolved scope

1. **Instrument discovery:** use the dedicated Kalshi Perps margin-market catalogue, not the binary prediction/event-market API. Retain every true `PERP` ticker across all asset classes; exclude rolling/dated instruments in the `FUTURE` ticker class, even where the catalogue omits `expiration_ts`. Continue listing all catalogue instruments in diagnostics, but only active, non-halted `PERP` contracts can enter a paper portfolio.
2. **History:** collect daily candlesticks from the Perps launch window (June 2026) and retain the earliest returned candle, observed history coverage, and any listing timestamp explicitly supplied by the API.
3. **Signal:** calculate daily-equivalent price returns and a rolling Sortino ratio using only the latest 63 valid daily-equivalent return observations, with a zero daily minimum acceptable return. Require all 63 valid observations before an asset can be ranked; returns older than the latest 63 observations do not affect its score.
4. **Paper portfolio:** select exactly one highest-Sortino long and one lowest-Sortino short from the eligible, currently tradable universe. Maintain 1x gross notional, 50% long and 50% short, and full daily close/reopen. Apply actual settled funding events to open paper positions.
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
- **Sortino:** arithmetic mean daily-equivalent return above a 0% daily minimum acceptable return divided by downside deviation. Downside deviation is `sqrt(mean(min(daily_return, 0)^2))`, calculated over exactly the latest 63 valid daily-equivalent return observations.
- A zero downside denominator is undefined and is not promoted to an artificial infinite score.
- At least **63 valid daily-equivalent return observations** are required before a market can enter the Sortino ranking. Since the first valid daily close creates no return, this normally requires at least 64 usable daily closes. This is a history-sufficiency gate, not a symbol/asset-class restriction: newer contracts remain in the tracked universe and their observation counts are reported until they qualify.
- Once qualified, each market's Sortino uses **only its latest 63 valid daily-equivalent return observations**. Older returns are excluded from the current score. This is an observation-based rolling window, not a strict 63-calendar-date cutoff: when a weekend or holiday closure separates valid closes, the return is geometrically normalized to a daily-equivalent observation, and 63 observations may therefore span more than 63 calendar dates. Missing closes are never fabricated; gaps over seven days remain excluded.
- At every daily reset, rank all eligible, currently tradable markets. Select exactly the single highest-ranked market long and the single lowest-ranked market short. If fewer than two suitable markets are available, do not open a one-sided portfolio. The existing book is flattened at reset when fresh exit marks are available; the engine retries on later five-minute runs until a valid pair can be opened.
- No separate minimum-negative-return count is imposed by this strategy version; the explicit eligibility rule is 63 valid daily-equivalent return observations.
- Only completed candle data returned by the exchange at decision time is used. A market that is closed at the reset is not opened merely to satisfy the rank.

### History-coverage qualification

The current public Perps market schema does **not** publish a per-market creation/listing timestamp. It exposes the ticker, status, expiry, mark/quote fields and other market metadata, but not a verified listing instant. Kalshi's product documentation says Perps began trading in June 2026, so collection begins on June 1, 2026 and records each instrument's earliest returned candle.

The missing listing timestamp affects how much total history coverage can be verified, but it does not change the rolling signal definition: the Sortino score uses only the latest 63 valid daily-equivalent returns. The first returned candle is not silently treated as a verified listing timestamp.

## Paper portfolio and execution assumptions

- **Daily decision:** use the first successful scheduled five-minute snapshot at or after 05:00 UTC each day. The repository cron runs at minutes 02, 07, 12, etc., so the normal first eligible snapshot is 05:02 UTC. Push and manual-dispatch runs collect marks and refresh reports but do not trigger the daily decision. GitHub scheduling remains best-effort, not a hard real-time guarantee.
- **Shared selection:** both paths use the same rolling 63-return Sortino ranking and exactly the same highest-ranked long and lowest-ranked short, subject to the 63-return eligibility gate and current tradability.
- **Equal-exposure path:** allocate 50% of marked equity to the long and 50% to the short, for 1.0x gross notional.
- **Inverse-volatility path:** allocate the two legs in proportion to their inverse realized daily volatility, using the latest up to 62 aligned daily-equivalent return observations. Require at least 30 common observations for the pair-risk estimate.
- **Risk matching:** calculate the historical daily volatility of the 50/50 equal-exposure long-minus-short pair and of the inverse-volatility weighted pair over the same aligned observations. Scale the inverse-volatility path's gross notional by the ratio of those volatilities. Cap the multiplier at 5.0x; when the cap binds, the report flags that exact target-risk matching was not achieved. This is a historical estimate, not a guarantee of future realized risk.
- **Independent accounting:** each path has separate cash, positions, realized and unrealized P&L, funding application and equity history. Both paths share the same market catalogue, five-minute snapshots, daily candles and ranking decision.
- **Daily reset:** close the previous book and reopen the new pair once per UTC date. If the pair, risk estimate, quote size, minimum size or fresh close marks fail validation, do not open a one-sided or partially sized portfolio; retry on later scheduled snapshots.
- **Entry/exit:** longs enter at displayed ask and exit at bid; shorts enter at bid and exit at ask. Displayed sizes are checked. When a valid quote is unavailable, the current mark is used only where the existing execution safeguards permit it.
- **Funding:** actual settled funding events are applied once per open-position/funding-event pair, independently for each path. Positive funding means longs pay shorts.
- **Fees:** no unverified fee schedule is invented; simulated exchange fees are zero by default and must be configured from a verified applicable schedule before interpreting results as net-of-fee performance.
- **Paper capital:** each path starts with the configured initial equity (USD 1,000 by default). The inverse-volatility path begins when this paired implementation is activated; its chart does not fabricate earlier performance.
- **Comparison start:** the equal-exposure chart retains the preceding eight-per-side strategy history for audit. It is not a one-pair backtest before the first successful reset under the 62-return / one-per-side rules. Use that successful reset as the head-to-head comparison start. The inverse-volatility path starts with its own initial equity at activation, without fabricated earlier history.

## Data quality and operational safety

- Public market-data GET requests only. No API key, trading credential or order endpoint is used.
- Expiring instruments, halted markets, stale marks, missing price data and insufficient history are not silently treated as valid signals.
- Decimal arithmetic is used for prices, quantities, funding and paper P&L.
- Daily bars, funding events and five-minute snapshots have database uniqueness keys to prevent duplicate processing.
- Daily rebalances use a SQLite savepoint for the close-and-replace operation. If either replacement leg fails validation, the entire rebalance is rolled back and the previously open book remains intact; one-sided or partially inserted replacement portfolios are not committed.
- A held market must be active and open before its position is simulated as closed. A market closed for its scheduled session is not treated as an executable mark-price exit; the prior position is retained until a valid close is available.
- Entry diagnostics distinguish missing/stale marks, inactive or halted markets, closed markets, invalid prices, below-minimum quantities and insufficient displayed quote size. A quote with no reported size retains the existing fallback behavior but is flagged as a warning rather than misclassified as insufficient liquidity.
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
| Sortino lookback | `63` observations | Fixed number of latest valid daily-equivalent returns used to calculate each ranking score |
| `PAPER_DAILY_CLOSE_UTC_TIME` | `05:00` | Daily decision cutoff; execute on the first scheduled five-minute snapshot at or after this UTC time |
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
- `equity_curve.svg` — equal-exposure and inverse-volatility risk-matched NAV comparison with an initial-capital reference line.
- `drawdown_curve.svg` — equal-exposure portfolio peak-to-trough drawdown chart.
- `inverse_volatility_equity_curve.svg` — the independent inverse-volatility path's observed equity history, using inverse-volatility leg weights and leverage scaled to the equal-exposure pair's estimated risk. No pre-activation history is fabricated.
- `inverse_volatility_drawdown_curve.svg` — the inverse-volatility path's own drawdown from initial capital and its running high-water mark.
- `equity_curve.csv` — timestamped NAV history for both paths, with one mark per successful workflow invocation (five-minute target schedule).
- `trade_history.csv` — opens, closes and funding cash flows for both paths.
- `daily_rankings.csv` — Sortino score, score sample size, available-history observation count, ranking policy, rank and selected side. Historical rows are labeled with the policy that generated them.
- `market_universe.csv` — tracked markets, expiry/status, observed daily-equivalent return count and whether each perpetual passes the 63-observation history gate.
- `portfolio_ledger.csv` — one timestamp-ordered file containing both paths' equity observations and all opens, closes and funding events.
- `inverse_volatility_allocations.csv` — inverse-volatility weights, volatility estimates, leverage and leverage-cap diagnostics.
- `rebalance_diagnostics.csv` — timestamped attempts for both paths, selected contracts, rejection reasons and position counts before/after each attempt.
- `snapshots_YYYY-MM-DD.csv.gz` — compressed five-minute snapshot history for the previous completed UTC day.

## GitHub Actions

`.github/workflows/paper-simulation.yml` schedules the runner every five minutes and supports manual dispatch. The workflow uses a concurrency lock, restores/saves SQLite state, runs the test suite, and commits report changes to `main`.

A manual dispatch after the 05:00 UTC cutoff can perform the daily decision. Ordinary code pushes remain snapshot/report-only. A one-time push can deliberately request a daily decision by using the exact commit-message marker `[paper-daily-decision]`; that run resets only the two daily-decision completion markers, records their previous values, and then attempts both portfolio decisions. Candle history, cash, positions, funding, trades and equity observations are not erased by this reset.

## References

- [Kalshi Perpetual Futures product and trading-hour overview](https://kalshi.com/perpetuals/learn)
- [Kalshi historical funding rates](https://kalshi.com/perpetuals/learn/historical-funding-rates)
- [Kalshi funding mechanics](https://help.kalshi.com/en/articles/15357613-how-funding-works)
- [Perps REST API schema](https://github.com/TexasCoding/kalshi-python-sdk/blob/main/specs/perps_openapi.yaml)
