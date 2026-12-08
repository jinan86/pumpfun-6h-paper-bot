# Pump.fun 6H Paper Bot Sprint

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/jinan86/pumpfun-6h-paper-bot/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/jinan86/pumpfun-6h-paper-bot/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

Entry for the [Pump.fun 6H Paper Bot Sprint: Free Entry, Top 3 Win](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8): a deterministic paper-trading bot for the 6-hour pump.fun bonding-curve replay. Paper money only — 10 SOL, no real funds, no keys, no secrets.

## Strategy

An early-ignition scalper. Each batch, the bot folds the batch's trades into a small tape per curve (buy/sell SOL, buy trades, distinct buyers, first price, highest price since create) and buys a coin once, at ignition — a few buys from a few distinct buyers with positive net inflow, price up a little from its first print but not vertical, near its high, with real quote reserves between 1 and 45 SOL. Stake is 0.03 SOL or the 1%-of-real-reserve cap, whichever is smaller, never below 0.011 SOL so every filled buy clears the 0.01 SOL round-trip bar.

Exits are fast because the dev data says most fresh coins fade within minutes: sell everything at a −8% stop loss, on a trailing stop once the peak armed at +8% and then fell to 90% of the peak, on fading net flow while underwater, or after 300 slots; bank the whole position at +20%. A coverage probe fires only when momentum has stalled and fewer than 20 distinct coins have a filled ≥0.01 SOL buy, so the entry clears the 20-coin guardrail even in a thin window.

Deterministic by construction: no clock, no environment, no randomness; iteration is over insertion-ordered dicts and the batch's own event list, and every ratio is integer cross-multiplication, so two runs emit identical orders.

## Files

- `main.py` — the bot (Python 3.13, standard library only), speaking `agent-fun/replay/v2` on stdin/stdout.
- `vendor/makefun_bot.py` — the kit's Python SDK shim, copied byte-for-byte (excluded from authorship counts).

## Local validation

- Determinism: a synthetic `hello` + 15-batch input run twice with `PYTHONHASHSEED=0` produces byte-identical stdout; one reply per batch, none after `done`.
- Guardrails (same synthetic run): max 2 orders in any batch (cap 16), every buy ≥ 0.01 SOL, sells only for held coins, no stacked sells while one is in flight.
- Dev-window backtest (local Python port of the kit's replay engine, 128,058 events / 63,369 batches / 1,222 coins): **net −0.140 SOL, 306 fills, 153 distinct coins, 153 round trips ≥ 0.01 SOL, 30 winning trips, max drawdown 1.6%, 0 rejected orders**. Without failed transactions −0.138 SOL; at 2× fees −0.269 SOL. For calibration, the kit's own momentum pilot scores −9.39 SOL with 95% drawdown on the same window, so the dev regime is brutal and this bot is built to survive it: tiny stakes, fast exits, 1.6% drawdown, and coverage 7× the guardrail.
