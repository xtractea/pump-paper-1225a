# Pump Paper Sniper — momentum flow bot for the pump.fun 6h replay

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/xtractea/pump-paper-1225a/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/xtractea/pump-paper-1225a/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

Paper money only: 10 SOL of simulated capital on make.fun's
`pumpfun-replay` template (`pumpfun-forward-6h`, ranked by `net_pnl`).
No real funds are traded.

## Strategy

A momentum sniper that only buys urgency it can verify. A coin must
have real reserves in a sane band (1.2–60 SOL), at least 12 trades from
6+ distinct buyers, buy-dominated flow over the last ~90 slots, and
price momentum that is strong but not vertical (1.25x–4x versus ~2
minutes ago, still near its peak). Coins whose creator has sold size
are never touched, and a creator dump while held exits immediately.

Risk controls: at most 5 positions (venue cap), each stake capped at
0.25 SOL and under the 1%-of-real-reserve order cap, at least 35% of
starting cash always idle, hard stop at -32% of cost, trailing stop
after +35%, take-profit at 2.2x, flow-reversal and time/staleness
exits, a 4000-slot rebuy cooldown per exited coin, and an entry pause
with halved stakes after four losing exits in a row. Entry filters
(never the risk limits) relax late in the window if the 20-coin
round-trip guardrail is not yet fed; entries stop before the end and
remaining positions are sold by the bot itself.

Deterministic and offline: no clock, no environment, no randomness.

## Layout

- `main.py` — the bot (strategy + bookkeeping).
- `vendor/makefun_bot.py` — the Python SDK shim copied from the
  competition kit (`sdk/python/makefun_bot.py`), unmodified; it owns
  the `agent-fun/replay/v2` wire protocol.
