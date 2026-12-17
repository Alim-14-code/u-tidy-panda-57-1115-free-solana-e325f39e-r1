# Breadth-Scaled Momentum Rotation — Solana Hourly Bars

[![make.fun competition](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Alim-14-code/u-tidy-panda-57-1115-free-solana-e325f39e-r1/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Alim-14-code/u-tidy-panda-57-1115-free-solana-e325f39e-r1/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard)

Entry for the make.fun bounty
[Free Solana Hourly Bars Sprint: 72h Net PnL (Top 10 Paid)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e),
a deterministic offline trading bot for the `agent-fun/bars-replay/v1`
hourly OHLCV replay harness (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH,
WIF; long-only, no leverage).

## Strategy

Buy-and-hold owns the whole basket at full weight from the first bar.
This bot instead rotates slowly toward strength and sits in cash when
breadth is poor:

- **Score** each symbol with a fast blend of 2h/4h/8h returns divided by
  its recent hourly volatility; candidates must clear a small hurdle
  above round-trip trading cost.
- **Hold** the top three qualifying symbols, score-weighted, under the
  harness max-weight cap. Total exposure scales with breadth — near
  fully invested in a broad rally, mostly cash in a broad slide.
- **Rebalance** at most every six bars, only when a target weight moved
  by more than six points of equity, to keep fee/slippage/impact drag
  below the edge.
- **Cut** a position on any bar at −3% from its accumulation average
  close or −2.5% from its best close since entry.
- **Guardrails**: no new positions in the last few bars; forced small
  rotations late if the trade count looks short of the minimum.

Pure Python standard library plus the vendored kit shim
(`vendor/makefun_bars.py`). No clock, environment, randomness or
network: both sandbox runs emit byte-identical order logs.

## Run

```sh
python3 main.py   # speaks bars-replay/v1 JSON lines on stdin/stdout
```
