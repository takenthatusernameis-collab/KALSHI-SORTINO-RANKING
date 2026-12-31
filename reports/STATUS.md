# Kalshi Sortino Paper Simulation — STATUS

- Last report generated: 2026-12-31T09:51:10+00:00
- Last successful daily reset (UTC): 2026-12-30
- Total margin markets in API catalogue: 151
- True no-expiry PERP contracts tracked: 145
- Non-perpetual futures excluded from ranking: 6
- Active, non-halted PERP contracts: 144
- PERP contracts passing the Sortino history gate: 27
- Rolling Sortino lookback: latest 63 valid daily-equivalent return observations
- Minimum daily-equivalent return observations for ranking: 63
- Positions selected per side: 1
- Current configured ranking policy (next eligible daily decision): rolling 63-observation daily-equivalent Sortino; at least 63 valid daily-equivalent returns; one long and one short
- Policy used at last successful reset: rolling 63-observation daily-equivalent Sortino; at least 63 valid daily-equivalent returns; one long and one short
- Rankable PERP markets at last reset: 27
- Open paper positions: 2
- Initial paper equity (USD): 1000

## Latest rebalance diagnostics

| Strategy | Attempt UTC | Outcome | Selected long | Selected short | Open positions before → after | Details |
|---|---|---|---|---|---:|---|
| equal_exposure | 2026-12-31T09:51:10+00:00 | replacement_entry_rejected | KXVVVPERP | KXXRPPERP | 2 → 2 | {"rejections": [{"reason": "insufficient_displayed_size:133.743897>86.52", "side": "long", "ticker": "KXVVVPERP"}, {"reason": "insufficient_displayed_size:658.707140>99.45", "side": "short", "ticker": "KXXRPPERP"}], "selected_long": ["KXVVVPERP"], "selected_short": ["KXXRPPERP"], "target_equity": "1003.079233655861593297200759", "warnings": []} |
| inverse_volatility_risk_matched | 2026-12-31T09:51:10+00:00 | replacement_entry_rejected | KXVVVPERP | KXXRPPERP | 2 → 2 | {"rejections": [{"reason": "insufficient_displayed_size:664.860970>99.45", "side": "short", "ticker": "KXXRPPERP"}], "selected_long": ["KXVVVPERP"], "selected_short": ["KXXRPPERP"], "warnings": []} |

[Full rebalance attempt history](rebalance_diagnostics.csv)
- Latest marked equity (USD): 1126.08363355
- Total return since initial capital: +12.6084%
- Cash (USD): 1182.53477839
- Unrealized P&L (USD): -56.45114484
- Long exposure (USD): 594.72670722
- Short exposure (USD): 651.17784887
- Net exposure (USD): -56.45114166
- Maximum observed drawdown: -8.3888%
- Equity observations: 119
- Equity history start: 2026-12-08T15:01:20+00:00
- Latest equity mark: 2026-12-31T09:51:10+00:00

## Equity curve

![Kalshi Sortino paper equity curve](equity_curve.svg)

[Full captured equity history](equity_curve.csv)

## Drawdown

![Kalshi Sortino paper drawdown](drawdown_curve.svg)


## Current paper positions

| Ticker | Side | Quantity | Entry price | Entry time (UTC) |
|---|---:|---:|---:|---|
| KXCOPPERPERP | short | 107.212712 | 5.5149 | 2026-12-30T22:14:58+00:00 |
| KXVVVPERP | long | 162.409325 | 3.6406 | 2026-12-30T22:14:58+00:00 |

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
| Equal exposure (50% long / 50% short) | 1126.083634 | +12.6084% | 2 |
| Inverse volatility, risk-matched | 960.178745 | -3.9821% | 2 |

### Current inverse-volatility leg sizes

| Ticker | Side | Gross allocation | Contracts | Entry price | Executed entry notional (USD) | Target notional (USD) | Leverage |
|---|---:|---:|---:|---:|---:|---:|---:|
| KXCOPPERPERP | short | 82.12% | 390.865526 | 5.472 | 2138.82 | 2138.82 | 2.2877x |
| KXVVVPERP | long | 17.88% | 142.584513 | 3.2651 | 465.55 | 465.55 | 2.2877x |

Executed entry notional is actual contract quantity × entry price; target notional is the pre-rounding sizing target. Gross allocation is each leg's share of the pair's total notional.


- Daily decision time: first scheduled five-minute snapshot at or after 05:00 UTC (the configured cron normally first runs at :02).
- Last successful equal-exposure reset: 2026-12-30; latest attempt: 2026-12-31T09:51:10+00:00 (replacement_entry_rejected).
- Last successful inverse-volatility reset: 2026-12-28; latest attempt: 2026-12-31T09:51:10+00:00 (replacement_entry_rejected).
- Inverse-volatility sizing: leg weights proportional to 1 / realized daily volatility; risk multiplier matches the equal-exposure pair's estimated daily volatility over the latest up to 62 aligned returns.
- Minimum aligned observations for risk sizing: 30; maximum leverage: 5.0x. When the cap binds or the risk estimate is unavailable, the report does not claim an exact risk match.
- The risk match is a historical estimate, not a guarantee of future realized risk. Each path maintains independent cash, positions, funding and P&L.

### Inverse-volatility risk-matched equity path

![Inverse-volatility risk-matched equity curve](inverse_volatility_equity_curve.svg)

### Inverse-volatility risk-matched drawdown

![Inverse-volatility risk-matched drawdown](inverse_volatility_drawdown_curve.svg)

[Combined event ledger: both equity curves, opens, closes and funding events](portfolio_ledger.csv)

[Combined trade history](trade_history.csv) · [Inverse-volatility sizing diagnostics](inverse_volatility_allocations.csv)


- Latest pair: KXVVVPERP long / KXCOPPERPERP short.
- Inverse-vol weights: long 0.1788, short 0.8212.
- Risk target: 2.792534% daily; estimated after leverage: 2.792534%.
- Leverage used: 2.2877x (raw 2.2877x); cap hit: no.

- Daily-decision marker reset audit: 2026-12-09T06:25:37+00:00 UTC; reason: one_time_marked_commit_trigger.
- Previous equal-exposure completion date: 2026-12-08.
- Previous inverse-volatility completion date: not_set.
- One-time trigger commit SHA: dc201925377040beb2c11c4d274165addf261a3542db60608f28d24adc49ebb4.
<!-- END GENERATED PARALLEL PORTFOLIO SECTION -->
