# Kalshi Sortino Paper Simulation — STATUS

- Last report generated: 2026-12-09T07:42:32+00:00
- Last successful daily reset (UTC): 2026-12-09
- Total margin markets in API catalogue: 145
- True no-expiry PERP contracts tracked: 139
- Non-perpetual futures excluded from ranking: 6
- Active, non-halted PERP contracts: 136
- PERP contracts passing the Sortino history gate: 23
- Rolling Sortino lookback: latest 63 valid daily-equivalent return observations
- Minimum daily-equivalent return observations for ranking: 63
- Positions selected per side: 1
- Current configured ranking policy (next eligible daily decision): rolling 63-observation daily-equivalent Sortino; at least 63 valid daily-equivalent returns; one long and one short
- Policy used at last successful reset: cumulative available-history Sortino; at least 62 valid daily-equivalent returns; one long and one short
- Rankable PERP markets at last reset: 23
- Open paper positions: 2
- Initial paper equity (USD): 1000
- Existing positions predate the current rolling 63-return / one-per-side policy; they will be flattened at the next daily reset attempt when fresh exit marks are available.
- Latest marked equity (USD): 1013.85540358
- Total return since initial capital: +1.3855%
- Cash (USD): 1003.46820358
- Unrealized P&L (USD): +10.38720000
- Long exposure (USD): 516.73560000
- Short exposure (USD): 507.69840000
- Net exposure (USD): +9.03720000
- Maximum observed drawdown: -0.2538%
- Equity observations: 33
- Equity history start: 2026-12-08T15:01:20+00:00
- Latest equity mark: 2026-12-09T07:42:32+00:00

## Equity curve

![Kalshi Sortino paper equity curve](equity_curve.svg)

[Full captured equity history](equity_curve.csv)

## Drawdown

![Kalshi Sortino paper drawdown](drawdown_curve.svg)


## Current paper positions

| Ticker | Side | Quantity | Entry price | Entry time (UTC) |
|---|---:|---:|---:|---|
| KXUNIPERP | short | 132 | 3.7992 | 2026-12-09T06:25:37+00:00 |
| KXVVVPERP | long | 223 | 2.2428 | 2026-12-09T06:25:37+00:00 |

## Data-quality warnings

- None in the latest run.

## History-coverage qualification

The current public Perps API schema does not expose a per-market listing timestamp. The earliest returned candle is therefore a coverage boundary, not a verified listing date. This does not extend the Sortino sample: each score uses only the latest 63 valid daily-equivalent return observations, and older returns are excluded.

Paper-only. This program does not submit orders.

<!-- BEGIN GENERATED PARALLEL PORTFOLIO SECTION -->

## Parallel portfolio comparison

Both paths use the same daily Sortino-selected long and short contracts and the same five-minute market snapshots.

- 05:00 UTC is an operator-chosen daily decision cutoff, not an exchange-published official candle-close time. The cron normally first snapshots after it at 05:02 UTC.
- The equal-exposure series preserves its legacy eight-per-side history for audit. Its observations before the first successful 62-return / one-per-side reset are not results of the new one-pair policy. Use the first successful new-policy reset as the start of the head-to-head comparison.
- The inverse-volatility path starts with its own initial equity when activated; no pre-activation inverse-volatility performance is fabricated.

| Path | Latest equity (USD) | Return since path start | Open positions |
|---|---:|---:|---:|
| Equal exposure (50% long / 50% short) | 1013.855404 | +1.3855% | 2 |
| Inverse volatility, risk-matched | 1007.790800 | +0.7791% | 2 |

- Daily decision time: first scheduled five-minute snapshot at or after 05:00 UTC (the configured cron normally first runs at :02).
- Last equal-exposure decision: 2026-12-09; status: daily_decision_skipped_non_decision_event:push.
- Last inverse-volatility decision: 2026-12-09; status: success_opened_two_positions.
- Inverse-volatility sizing: leg weights proportional to 1 / realized daily volatility; risk multiplier matches the equal-exposure pair's estimated daily volatility over the latest up to 62 aligned returns.
- Minimum aligned observations for risk sizing: 30; maximum leverage: 5.0x. When the cap binds or the risk estimate is unavailable, the report does not claim an exact risk match.
- The risk match is a historical estimate, not a guarantee of future realized risk. Each path maintains independent cash, positions, funding and P&L.

### Inverse-volatility risk-matched equity path

![Inverse-volatility risk-matched equity curve](inverse_volatility_equity_curve.svg)

### Inverse-volatility risk-matched drawdown

![Inverse-volatility risk-matched drawdown](inverse_volatility_drawdown_curve.svg)

[Combined event ledger: both equity curves, opens, closes and funding events](portfolio_ledger.csv)

[Combined trade history](trade_history.csv) · [Inverse-volatility sizing diagnostics](inverse_volatility_allocations.csv)

### Inverse-volatility path positions

| Ticker | Side | Quantity | Entry price | Target notional (USD) | Leverage |
|---|---:|---:|---:|---:|---:|
| KXUNIPERP | short | 154 | 3.7992 | 586.3153311455017548431264163 | 1.0409249044196902x |
| KXVVVPERP | long | 202 | 2.2428 | 454.6095732741884451568735837 | 1.0409249044196902x |

- Latest pair: KXVVVPERP long / KXUNIPERP short.
- Inverse-vol weights: long 0.4367, short 0.5633.
- Risk target: 2.761515% daily; estimated after leverage: 2.761515%.
- Leverage used: 1.0409x (raw 1.0409x); cap hit: no.

- Daily-decision marker reset audit: 2026-12-09T06:25:37+00:00 UTC; reason: one_time_marked_commit_trigger.
- Previous equal-exposure completion date: 2026-12-08.
- Previous inverse-volatility completion date: not_set.
- One-time trigger commit SHA: dc201925377040beb2c11c4d274165addf261a3542db60608f28d24adc49ebb4.
<!-- END GENERATED PARALLEL PORTFOLIO SECTION -->
