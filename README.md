# hourly-solana-s196

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/ngadukun/hourly-solana-s196/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/ngadukun/hourly-solana-s196/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

An hourly Solana paper-trading bot for the [make.fun](https://make.fun) bounty
[Hourly Solana Trading Bot Sprint](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b).
It trades $10,000 of paper money across seven Solana assets on hourly bars
replayed by the `agent-fun/bars-replay/v1` harness. Nothing is traded for real:
no wallet, no network calls, no real funds.

## Strategy

Cash-first breadth rotation with a dip sleeve. The share of the seven assets
trading above their 12-bar EMA with positive 18h momentum sets momentum gross
exposure (0% in a weak tape, up to ~40% when breadth is strong), allocated to
the top three names by volatility-damped blended 6h/18h momentum, each capped
at 22% of equity. The heavier sleeve is mean reversion: up to three washed-out
names (RSI(14) < 32, latest bar turning up) get 12% slots each, harvested when
RSI reclaims 55 in profit. Every bar checks per-position stops (-6% vs cost),
overbought exits and profit trims; an 11% equity drawdown flattens the book
and cools down in cash for 10 bars. A light equal-weight starter basket covers
a cold start with no warmup history. Rebalances run every 4 bars and only when
a position is at least 5% of equity away from target, keeping fees low.

## Protocol

Newline-delimited JSON on stdin/stdout, exactly one reply per batch:

- in: `{"type":"hello", ...}` (no reply), then
  `{"type":"batch","seq":N,"t":ms,"bars":[...],"fills":[...],"account":{...}}`,
  finally `{"type":"done",...}` (no reply, exit 0)
- out: `{"type":"reply","seq":N,"orders":[...]}` — flushed after every batch,
  and nothing else is ever written to stdout. Malformed or unknown input lines
  are ignored without crashing.

## Run

```sh
python3 -P -s main.py
```

The bot reads harness messages from stdin and writes replies to stdout.
Python 3.13, standard library only, deterministic.
