# six-hour-pumpfun-sprint

[![make.fun · u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![rank](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/hellolucyheart/six-hour-pumpfun-sprint/rank.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
[![reward](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/hellolucyheart/six-hour-pumpfun-sprint/reward.svg)](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05?utm_source=github&utm_medium=readme&utm_campaign=u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)

**Lucy Sniper Mk II** — a paper-trading bot for make.fun's
[Six-Hour Pump.fun Paper Trading Sprint](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05).
It trades 10 SOL of paper money on a replay of recorded pump.fun
bonding-curve activity. Nothing is traded for real.

## How it trades

Snipe fresh launches that already show real buying, take profit in two
steps, cut losers fast:

- **Entry** — every coin is watched from its CreateEvent. In its first
  three slots the bot reads the opening tape: how big the creator's own
  buy was (at most 2.5 SOL), how many distinct wallets piled in with it
  (2–3 — a launch bundled by many wallets is usually the creator's cluster
  waiting to dump), whether the creator has already sold, how much real
  SOL the curve holds (0.5–30 SOL), and — the momentum gate — whether the
  price has already risen 3–45% over its create price on net buying
  (at least 3 trades behind it). Only launches that pass get one stake
  (0.12 SOL, capped at 90% of 1% of real reserves — the margin keeps the
  order inside the size cap when reserves shrink in the 2-slot latency),
  and only when the stake is at least 0.05 SOL, so the fixed tx fee never
  eats the trade.
- **Exits** — first take-profit at +15% sells half the position; the rest
  rides to +35%, a 8% trailing stop once up 8%, or a stop-out at −2% of
  cost after the first take-profit. Before any take-profit, a stop loss at
  −8%, an 8-slot time limit, a stale exit after 120 slots without a trade,
  and an immediate exit when the creator sells while the bot holds.
- **Guardrail pacing** — the 20-coin guardrail is met by the sniper
  entries plus a few probes: the bot aims for 24 coins, and a tiny probe
  (0.012 SOL, one at a time) opens only when the run is genuinely behind
  pace — the pace target is back-loaded, so probes stay quiet while
  launches arrive in bursts and only step in late if the guardrail is at
  risk.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

Python 3 standard library only — no third-party dependencies. The
`vendor/makefun_bot.py` file is the replay-protocol SDK shipped in the
competition kit. Deterministic: no clock, no randomness, no network, so
two runs of the same replay produce the same action log byte for byte.
