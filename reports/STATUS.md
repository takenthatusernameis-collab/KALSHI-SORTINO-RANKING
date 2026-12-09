# Kalshi Sortino Paper Simulation — STATUS

- Last report generated: 2026-12-09T06:08:01+00:00
- Last successful daily reset (UTC): 2026-12-08
- Total margin markets in API catalogue: 145
- True no-expiry PERP contracts tracked: 139
- Non-perpetual futures excluded from ranking: 6
- Active, non-halted PERP contracts: 136
- PERP contracts passing the Sortino history gate: 23
- Minimum daily-equivalent return observations: 62
- Positions selected per side: 1
- Sortino sample: full available valid history (not a rolling 62-day window)
- Policy used at last successful reset: previous policy; new policy applies at next successful reset
- Rankable PERP markets at last reset: 85
- Open paper positions: 16
- Initial paper equity (USD): 1000
- Existing positions predate the current 62-observation / one-per-side policy; they will be flattened at the next daily reset attempt when fresh exit marks are available.
- Latest marked equity (USD): 1004.22064559
- Total return since initial capital: +0.4221%
- Cash (USD): 1000.00221000
- Unrealized P&L (USD): +4.21843560
- Long exposure (USD): 499.91981043
- Short exposure (USD): 495.70137658
- Net exposure (USD): +4.21843384
- Maximum observed drawdown: -0.1310%
- Equity observations: 21
- Equity history start: 2026-12-08T15:01:20+00:00
- Latest equity mark: 2026-12-09T06:08:01+00:00

## Equity curve

![Kalshi Sortino paper equity curve](equity_curve.svg)

[Full captured equity history](equity_curve.csv)

## Drawdown

![Kalshi Sortino paper drawdown](drawdown_curve.svg)


## Current paper positions

| Ticker | Side | Quantity | Entry price | Entry time (UTC) |
|---|---:|---:|---:|---|
| KXADBEPERP | short | 14.183270 | 4.4066 | 2026-12-08T15:01:20+00:00 |
| KXBABAPERP | short | 35.923669 | 1.7398 | 2026-12-08T15:01:20+00:00 |
| KXBACPERP | short | 67.045698 | 0.9322 | 2026-12-08T15:01:20+00:00 |
| KXBKNGPERP | short | 20.448894 | 3.0564 | 2026-12-08T15:01:20+00:00 |
| KXCOSTPERP | long | 2.866039 | 21.8071 | 2026-12-08T15:01:20+00:00 |
| KXCSCOPERP | long | 27.163283 | 2.3009 | 2026-12-08T15:01:20+00:00 |
| KXDISPERP | long | 23.460080 | 2.6641 | 2026-12-08T15:01:20+00:00 |
| KXJPMPERP | short | 9.977172 | 6.2643 | 2026-12-08T15:01:20+00:00 |
| KXLMTPERP | long | 5.059172 | 12.3538 | 2026-12-08T15:01:20+00:00 |
| KXMCDPERP | long | 11.054316 | 5.6539 | 2026-12-08T15:01:20+00:00 |
| KXMSFTPERP | short | 6.633340 | 9.4221 | 2026-12-08T15:01:20+00:00 |
| KXNFLXPERP | short | 51.867219 | 1.2050 | 2026-12-08T15:01:20+00:00 |
| KXNVDAPERP | short | 23.820413 | 2.6238 | 2026-12-08T15:01:20+00:00 |
| KXPANWPERP | long | 6.628275 | 9.4293 | 2026-12-08T15:01:20+00:00 |
| KXPGPERP | long | 17.662352 | 3.5386 | 2026-12-08T15:01:20+00:00 |
| KXVZPERP | long | 64.036885 | 0.9760 | 2026-12-08T15:01:20+00:00 |

## Data-quality warnings

- None in the latest run.

## Lifetime-history qualification

The current public Perps API schema does not expose a per-market listing timestamp. Sortino therefore uses the earliest available daily candle and is labeled **lifetime available-history Sortino**, not a verified exact since-listing statistic. See README.

Paper-only. This program does not submit orders.

## Parallel portfolio comparison

Both paths use the same daily Sortino-selected long and short contracts and the same five-minute market snapshots.

- 05:00 UTC is an operator-chosen daily decision cutoff, not an exchange-published official candle-close time. The cron normally first snapshots after it at 05:02 UTC.
- The equal-exposure series preserves its legacy eight-per-side history for audit. Its observations before the first successful 62-return / one-per-side reset are not results of the new one-pair policy. Use the first successful new-policy reset as the start of the head-to-head comparison.
- The inverse-volatility path starts with its own initial equity when activated; no pre-activation inverse-volatility performance is fabricated.

| Path | Latest equity (USD) | Return since path start | Open positions |
|---|---:|---:|---:|
| Equal exposure (50% long / 50% short) | 1004.220646 | +0.4221% | 16 |
| Inverse volatility, risk-matched | 1000.000000 | +0.0000% | 0 |

- Daily decision time: first scheduled five-minute snapshot at or after 05:00 UTC (the configured cron normally first runs at :02).
- Last equal-exposure decision: 2026-12-08; status: daily_decision_skipped_non_schedule_event:workflow_dispatch.
- Last inverse-volatility decision: not yet completed; status: not recorded.
- Inverse-volatility sizing: leg weights proportional to 1 / realized daily volatility; risk multiplier matches the equal-exposure pair's estimated daily volatility over the latest up to 62 aligned returns.
- Minimum aligned observations for risk sizing: 30; maximum leverage: 5.0x. When the cap binds or the risk estimate is unavailable, the report does not claim an exact risk match.
- The risk match is a historical estimate, not a guarantee of future realized risk. Each path maintains independent cash, positions, funding and P&L.

![Equal exposure and inverse-volatility risk-matched equity curves](equity_curve.svg)

[Combined event ledger: both equity curves, opens, closes and funding events](portfolio_ledger.csv)

[Combined trade history](trade_history.csv) · [Inverse-volatility sizing diagnostics](inverse_volatility_allocations.csv)

### Inverse-volatility path positions

| Ticker | Side | Quantity | Entry price | Target notional (USD) | Leverage |
|---|---:|---:|---:|---:|---:|
| — | — | — | — | — | — |
