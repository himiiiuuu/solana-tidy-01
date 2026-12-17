# Regime-Gated Solana Basket

[![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/himiiiuuu/solana-tidy-01/rank.svg)](https://make.fun)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/himiiiuuu/solana-tidy-01/reward.svg)](https://make.fun)

Entry for the Free Solana Hourly Bars Sprint on [make.fun](https://make.fun):
a deterministic, stdlib-only Python bot speaking the bars-replay/v1 NDJSON
protocol on stdin/stdout.

It deploys a broad basket immediately so an early rally is never missed,
then breathes total exposure with the market's median 24h drift and
breadth, re-ranks names every 12 bars by volatility-scaled momentum with
an EMA tilt, and cuts losers with per-name stop-loss, trailing-stop, and
an equity drawdown brake. Orders only fire outside a no-trade band, so
fees stay small against the buy-and-hold bar.
