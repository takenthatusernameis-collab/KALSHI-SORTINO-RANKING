# Kalshi Sortino Paper Simulation — STATUS

- Last report generated: 2026-12-12T23:25:08+00:00
- Last successful daily reset (UTC): 2026-12-12
- Total margin markets in API catalogue: 150
- True no-expiry PERP contracts tracked: 144
- Non-perpetual futures excluded from ranking: 6
- Active, non-halted PERP contracts: 136
- PERP contracts passing the Sortino history gate: 23
- Rolling Sortino lookback: latest 63 valid daily-equivalent return observations
- Minimum daily-equivalent return observations for ranking: 63
- Positions selected per side: 1
- Current configured ranking policy (next eligible daily decision): rolling 63-observation daily-equivalent Sortino; at least 63 valid daily-equivalent returns; one long and one short
- Policy used at last successful reset: rolling 63-observation daily-equivalent Sortino; at least 63 valid daily-equivalent returns; one long and one short
- Rankable PERP markets at last reset: 23
- Open paper positions: 2
- Initial paper equity (USD): 1000
- Latest marked equity (USD): 1013.22401179
- Total return since initial capital: +1.3224%
- Cash (USD): 1008.15651179
- Unrealized P&L (USD): +5.06750000
- Long exposure (USD): 496.50950000
- Short exposure (USD): 493.16480000
- Net exposure (USD): +3.34470000
- Maximum observed drawdown: -3.9686%
- Equity observations: 39
- Equity history start: 2026-12-08T15:01:20+00:00
- Latest equity mark: 2026-12-12T23:25:08+00:00

## Equity curve

![Kalshi Sortino paper equity curve](equity_curve.svg)

[Full captured equity history](equity_curve.csv)

## Drawdown

![Kalshi Sortino paper drawdown](drawdown_curve.svg)


## Current paper positions

| Ticker | Side | Quantity | Entry price | Entry time (UTC) |
|---|---:|---:|---:|---|
| KXADAPERP | short | 4016 | 0.1255 | 2026-12-12T07:51:13+00:00 |
| KXVVVPERP | long | 223 | 2.2524 | 2026-12-12T07:51:13+00:00 |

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
| Equal exposure (50% long / 50% short) | 1013.224012 | +1.3224% | 2 |
| Inverse volatility, risk-matched | 1031.168724 | +3.1169% | 2 |

- Daily decision time: first scheduled five-minute snapshot at or after 05:00 UTC (the configured cron normally first runs at :02).
- Last equal-exposure decision: 2026-12-12; status: already_rebalanced_today.
- Last inverse-volatility decision: 2026-12-12; status: success_opened_two_positions.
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
| KXADAPERP | short | 6418 | 0.1255 | 805.5228234275960713734371167 | 1.2209463504452658x |
| KXVVVPERP | long | 194 | 2.2524 | 438.6766903698945847786896275 | 1.2209463504452658x |

- Latest pair: KXVVVPERP long / KXADAPERP short.
- Inverse-vol weights: long 0.3526, short 0.6474.
- Risk target: 2.834357% daily; estimated after leverage: 2.834357%.
- Leverage used: 1.2209x (raw 1.2209x); cap hit: no.

- Daily-decision marker reset audit: 2026-12-09T06:25:37+00:00 UTC; reason: one_time_marked_commit_trigger.
- Previous equal-exposure completion date: 2026-12-08.
- Previous inverse-volatility completion date: not_set.
- One-time trigger commit SHA: dc201925377040beb2c11c4d274165addf261a3542db60608f28d24adc49ebb4.
<!-- END GENERATED PARALLEL PORTFOLIO SECTION -->
