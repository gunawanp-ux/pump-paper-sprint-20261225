# Pump Paper Sprint — Momentum With Proof

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/gunawanp-ux/pump-paper-sprint-20261225/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/gunawanp-ux/pump-paper-sprint-20261225/reward.svg)

Deterministic paper-trading bot for the make.fun `pumpfun-replay/v2`
harness (6-hour Pump.fun bonding-curve replay, 10 SOL paper capital).
No real funds, no network, no randomness.

## Strategy

Most new bonding-curve coins die, so the bot never buys a launch blind.
A coin only becomes a candidate after it has already proven demand:

- real SOL reserve between 2.5 and 68 SOL (liquid, not yet graduating),
- at least 14 trades from at least 7 distinct buyers,
- buy share of volume at least 60%, and at least 63% of the decayed
  recent flow (half-life ~700 slots) on the buy side,
- price up 12%–350% from first sight, fast EMA above slow EMA, and
  price still within 20% of its peak (not already dumping),
- creator has never sold, and no whale sell (>12% of real reserve)
  in the last 600 slots.

Candidates are scored on momentum, flow imbalance, buyer count and
liquidity, minus an over-extension penalty. Position size is about
0.2–0.35 SOL, always capped at 0.85% of the coin's real reserve
(harness cap is 1%), with at most 5 open positions.

Exits: sell half at +120% net of estimated fees, everything at +300%,
a trailing stop once up 45% (give back at most a third of the peak
value), a hard stop at −26%, immediate exit if the creator sells or
the curve completes, plus stale/time stops and an end-of-window flatten.
A mint is never bought twice, and a failed buy blacklists the mint.

If the pace of distinct coins traded falls behind what the
20-round-trip guardrail needs, entry thresholds loosen in two steps
and position size shrinks, so the guardrail is met without betting
the bankroll on filler trades.

## Run

The harness speaks newline-delimited JSON on stdin/stdout
(`hello`, then `batch` messages; the bot answers one `reply` per batch
echoing `seq`, with buy orders in `quote_lamports` and sell orders in
`token_amount`):

```sh
python3 main.py < batches.ndjson
```
