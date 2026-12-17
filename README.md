# Strong-Flow Continuous Ladder — Pump.fun 6H Paper Sprint (Dec 17)

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/quintana111/pump-fun-6h-paper-sprint-dec-17/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/quintana111/pump-fun-6h-paper-sprint-dec-17/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

A deterministic paper-trading bot for make.fun's Pump.fun 6H Paper Sprint (Dec 17),
scored by the house template `pumpfun-replay` on `pumpfun-forward-6h`, ranked by
net PnL. Python 3.13, standard library only, protocol `agent-fun/replay/v2`.

## Strategy — strong-flow continuous ladder

The money in these sprints is in the right tail: coins that run 10–100x. The bot
buys only young mints with proven buy flow, then pyramids into strength and banks
along the way instead of capping upside at a fixed take-profit.

- **Entry:** mint at most 30,000 slots old; price up +6% to +60% from first seen;
  at least 4 trades; last-25-trade flow with at least 5 buys of ≥0.15 SOL and
  total buy volume ≥4x total sell volume.
- **Size:** 0.40 SOL per entry, capped at 1% of the mint's real reserves.
  One entry per mint, at most 5 new entries per batch, no new entries after
  first slot + 90,000.
- **Pyramid adds:** while a position is up ≥+10% and flow stays buy-dominated,
  add the same size every batch.
- **Partial banks:** while a position is up ≥+30%, sell 10% of the held tokens
  every batch.
- **Exits:** stop loss −8%; trailing stop armed at +25% with a 12-point
  giveback; stale exit after 8,000 slots while up less than +40%.

This is the sweep champion from the Dec 15 sprint on the identical frozen dev
dataset (dev +0.298 SOL), re-implemented fresh for the Dec 17 competition.

## Layout

- `main.py` — the bot (entrypoint; the grader runs `python3 -P -s main.py`).
- `vendor/makefun_bot.py` — the kit's `agent-fun/replay/v2` shim, vendored
  unchanged from the competition kit's `sdk/python/makefun_bot.py`.
- `.makefun/owner.json` — claim file naming the payout wallet.

## Determinism

No randomness, no network, no wall-clock dependence. All state derives from the
harness message stream; iteration is over insertion-ordered dicts only.

## License

MIT — see `LICENSE`.
