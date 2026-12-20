# Kalshi Sortino Paper Simulation — STATUS

- Last report generated: 2026-12-20T02:03:21+00:00
- Last successful daily reset (UTC): 2026-12-19
- Total margin markets in API catalogue: 153
- True no-expiry PERP contracts tracked: 147
- Non-perpetual futures excluded from ranking: 6
- Active, non-halted PERP contracts: 141
- PERP contracts passing the Sortino history gate: 26
- Rolling Sortino lookback: latest 63 valid daily-equivalent return observations
- Minimum daily-equivalent return observations for ranking: 63
- Positions selected per side: 1
- Current configured ranking policy (next eligible daily decision): rolling 63-observation daily-equivalent Sortino; at least 63 valid daily-equivalent returns; one long and one short
- Policy used at last successful reset: rolling 63-observation daily-equivalent Sortino; at least 63 valid daily-equivalent returns; one long and one short
- Rankable PERP markets at last reset: 26
- Open paper positions: 2
- Initial paper equity (USD): 1000

## Latest rebalance diagnostics

| Strategy | Attempt UTC | Outcome | Selected long | Selected short | Open positions before → after | Details |
|---|---|---|---|---|---:|---|
| equal_exposure | 2026-12-19T21:38:32+00:00 | success | KXVVVPERP | KXSOLPERP | 0 → 2 | {"entry_validation": "{\"opened_positions\": 2, \"rejections\": [], \"selected_long\": [\"KXVVVPERP\"], \"selected_short\": [\"KXSOLPERP\"], \"target_equity\": \"1061.146281648659040735761892\", \"warnings\": []}", "opened_positions": 2} |
| inverse_volatility_risk_matched | 2026-12-19T21:38:32+00:00 | success | KXVVVPERP | KXSOLPERP | 0 → 2 | {"common_return_observations": 62, "entry_validation": "{\"opened_positions\": 2, \"rejections\": [], \"selected_long\": [\"KXVVVPERP\"], \"selected_short\": [\"KXSOLPERP\"], \"warnings\": []}", "leverage_used": 1.2160966434661733, "opened_positions": 2} |

[Full rebalance attempt history](rebalance_diagnostics.csv)
- Latest marked equity (USD): 1081.96450376
- Total return since initial capital: +8.1965%
- Cash (USD): 1061.14628165
- Unrealized P&L (USD): +20.81822211
- Long exposure (USD): 549.53997247
- Short exposure (USD): 528.72174599
- Net exposure (USD): +20.81822649
- Maximum observed drawdown: -4.1762%
- Equity observations: 72
- Equity history start: 2026-12-08T15:01:20+00:00
- Latest equity mark: 2026-12-20T02:03:21+00:00

## Equity curve

![Kalshi Sortino paper equity curve](equity_curve.svg)

[Full captured equity history](equity_curve.csv)

## Drawdown

![Kalshi Sortino paper drawdown](drawdown_curve.svg)


## Current paper positions

| Ticker | Side | Quantity | Entry price | Entry time (UTC) |
|---|---:|---:|---:|---|
| KXSOLPERP | short | 88.161433 | 6.0182 | 2026-12-19T21:38:32+00:00 |
| KXVVVPERP | long | 184.502257 | 2.8757 | 2026-12-19T21:38:32+00:00 |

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
| Equal exposure (50% long / 50% short) | 1081.964504 | +8.1965% | 2 |
| Inverse volatility, risk-matched | 1105.758725 | +10.5759% | 2 |

### Current inverse-volatility leg sizes

| Ticker | Side | Gross allocation | Contracts | Entry price | Executed entry notional (USD) | Target notional (USD) | Leverage |
|---|---:|---:|---:|---:|---:|---:|---:|
| KXSOLPERP | short | 64.41% | 141.342799 | 6.0182 | 850.63 | 850.63 | 1.2161x |
| KXVVVPERP | long | 35.59% | 163.451266 | 2.8757 | 470.04 | 470.04 | 1.2161x |

Executed entry notional is actual contract quantity × entry price; target notional is the pre-rounding sizing target. Gross allocation is each leg's share of the pair's total notional.


- Daily decision time: first scheduled five-minute snapshot at or after 05:00 UTC (the configured cron normally first runs at :02).
- Last successful equal-exposure reset: 2026-12-19; latest attempt: 2026-12-19T21:38:32+00:00 (success).
- Last successful inverse-volatility reset: 2026-12-19; latest attempt: 2026-12-19T21:38:32+00:00 (success).
- Inverse-volatility sizing: leg weights proportional to 1 / realized daily volatility; risk multiplier matches the equal-exposure pair's estimated daily volatility over the latest up to 62 aligned returns.
- Minimum aligned observations for risk sizing: 30; maximum leverage: 5.0x. When the cap binds or the risk estimate is unavailable, the report does not claim an exact risk match.
- The risk match is a historical estimate, not a guarantee of future realized risk. Each path maintains independent cash, positions, funding and P&L.

### Inverse-volatility risk-matched equity path

![Inverse-volatility risk-matched equity curve](inverse_volatility_equity_curve.svg)

### Inverse-volatility risk-matched drawdown

![Inverse-volatility risk-matched drawdown](inverse_volatility_drawdown_curve.svg)

[Combined event ledger: both equity curves, opens, closes and funding events](portfolio_ledger.csv)

[Combined trade history](trade_history.csv) · [Inverse-volatility sizing diagnostics](inverse_volatility_allocations.csv)


- Latest pair: KXVVVPERP long / KXSOLPERP short.
- Inverse-vol weights: long 0.3559, short 0.6441.
- Risk target: 2.787414% daily; estimated after leverage: 2.787414%.
- Leverage used: 1.2161x (raw 1.2161x); cap hit: no.

- Daily-decision marker reset audit: 2026-12-09T06:25:37+00:00 UTC; reason: one_time_marked_commit_trigger.
- Previous equal-exposure completion date: 2026-12-08.
- Previous inverse-volatility completion date: not_set.
- One-time trigger commit SHA: dc201925377040beb2c11c4d274165addf261a3542db60608f28d24adc49ebb4.
<!-- END GENERATED PARALLEL PORTFOLIO SECTION -->
