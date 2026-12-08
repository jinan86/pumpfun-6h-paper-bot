"""Pump.fun 6H paper bot: early-ignition scalper with fast exits.

Strategy, from first principles on the bonding-curve replay:

The hello message hands us 10 SOL of paper capital, caps of 5 open
positions and 16 orders per batch, a 2-slot latency, and fees of 95 bps
protocol + 30 bps creator plus 105_000 lamports per sent order. Every
batch of events carries the trades that happened on that slot, so each
batch we fold its TradeEvents into a small tape per curve: how many SOL
bought and sold, how many buy trades, how many distinct buyers, the
first price, and the highest price since the curve was created.

A coin becomes a buy at ignition, not after the run: at least
MIN_AGE_SLOTS old, at least MIN_BUY_TRADES buys from at least
MIN_BUYERS distinct buyers, net inflow of at least MIN_NET_LAMPORTS,
price up at least MIN_UP_BPS from its first print but no more than
MAX_UP_BPS, price within NEAR_HIGH_BPS of its high since create, real
quote reserves between MIN_RQ_LAMPORTS and MAX_RQ_LAMPORTS, and the
latest trade a buy. One buy per coin, STAKE_LAMPORTS or the 1%-of-real-
reserve cap, whichever is smaller, but never below MIN_BUY_LAMPORTS
(0.011 SOL, so the filled amount stays above the 0.01 SOL round-trip
bar after fee rounding). The dev-window data says most fresh coins fade
within minutes, so entries are small and exits are fast.

Exits are per position, decided from the same batch before any new
orders are emitted: sell everything on a stop loss (value at or below
STOP_LOSS_BPS of cost), on a trailing stop once the peak value armed at
TRAIL_ARM_BPS and then fell to TRAIL_DROP_BPS of the peak, on a fade
(net flow over FADE_WINDOW_SLOTS below FADE_NET_LAMPORTS while under
water), or at MAX_HOLD_SLOTS. At TAKE_PROFIT_BPS we bank the whole
position (TAKE_PROFIT_SELL_ALL); with it off we would sell half the
tokens and let the rest ride the trailing stop, and the peak tracker
resets on a half sale so the trailing stop measures the remaining half
correctly. A sell is
never stacked on a mint whose sell is still in flight, and never sent
when its quote out exceeds the curve's real quote reserves, because the
market refuses both.

A coverage probe keeps the entry above the 20-coin guardrail: it only
fires once the run is past PROBE_START_SLOTS, fewer than PROBE_TARGET
distinct coins have a filled buy of at least 0.01 SOL, and no momentum
buy has landed for 1000 slots, so in a healthy run it never fires at
all. When it does fire it buys PROBE_STAKE_LAMPORTS of the most liquid
fresh curve with positive net flow, and the probe exits on the same
rules with a shorter hold.

Determinism: no clock, no environment, no randomness; iteration is over
insertion-ordered dicts and the batch's own event list, sets are used
only for membership and length, and every ratio is integer
cross-multiplication, so two runs with the same hello and batches emit
the same orders byte for byte.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000

# --- sizing (lamports) ---
STAKE_LAMPORTS = 30_000_000            # 0.03 SOL per ignition entry
MIN_BUY_LAMPORTS = 11_000_000          # 0.011 SOL: filled amount stays >= 0.01 SOL
PROBE_STAKE_LAMPORTS = 11_000_000      # 0.011 SOL coverage probe
PROBE_TARGET = 20                      # distinct coins with a >= 0.01 SOL buy fill
MIN_ROUND_TRIP_LAMPORTS = 10_000_000   # 0.01 SOL guardrail bar

# --- entry signal ---
MIN_AGE_SLOTS = 10
MAX_AGE_SLOTS = 300
MIN_BUY_TRADES = 3
MIN_BUYERS = 3
MIN_NET_LAMPORTS = 100_000_000         # 0.10 SOL net inflow
MIN_UP_BPS = 200                       # price up >= 2% from the first print
MAX_UP_BPS = 3000                      # ... and <= 30%: never chase a vertical
NEAR_HIGH_BPS = 8500                   # price within 15% of its high since create
MIN_RQ_LAMPORTS = 1 * SOL
MAX_RQ_LAMPORTS = 45 * SOL
PROBE_MIN_RQ_LAMPORTS = 2 * SOL
PROBE_MAX_AGE_SLOTS = 3000
PROBE_MIN_BUY_TRADES = 3
PROBE_START_SLOTS = 3000
PROBE_STALL_SLOTS = 1000

# --- exits ---
STOP_LOSS_BPS = 9200                   # sell all at 92% of cost
TRAIL_ARM_BPS = 10800                  # trailing stop arms at 108% of cost
TRAIL_DROP_BPS = 9000                  # ... sells all at 90% of the peak value
TAKE_PROFIT_BPS = 12000                # bank the whole position at 120% of cost
TAKE_PROFIT_SELL_ALL = True            # True: bank the whole position at TAKE_PROFIT_BPS
MAX_HOLD_SLOTS = 300
PROBE_HOLD_SLOTS = 300
FADE_WINDOW_SLOTS = 150
FADE_NET_LAMPORTS = -200_000_000       # -0.20 SOL net flow over the fade window

# --- fees / slippage ---
PROTOCOL_FEE_BPS = 95
CREATOR_FEE_BPS = 30
MAX_SLIPPAGE_BPS = 5000
SELL_SLIPPAGE_BPS = 10_000


class CurveTape:
    """The tape we keep per curve: trade flow and price extremes since create."""

    __slots__ = (
        "created_slot", "complete", "first_vq", "first_vt", "high_vq", "high_vt",
        "buy_lamports", "sell_lamports", "buy_trades", "buyers", "last_is_buy",
        "recent", "entries", "entry_slot", "peak_value", "half_sold", "probe",
    )

    def __init__(self, created_slot, vq, vt):
        self.created_slot = created_slot
        self.complete = False
        self.first_vq = vq
        self.first_vt = vt
        self.high_vq = vq
        self.high_vt = vt
        self.buy_lamports = 0
        self.sell_lamports = 0
        self.buy_trades = 0
        self.buyers = set()
        self.last_is_buy = False
        self.recent = []  # [slot, signed lamports] inside the fade window
        self.entries = 0
        self.entry_slot = -1
        self.peak_value = 0
        self.half_sold = False
        self.probe = False


#: Tapes by mint, in first-seen order; only membership/length touch the sets.
tapes = {}
#: Mints with a filled buy of at least MIN_ROUND_TRIP_LAMPORTS.
covered = set()
#: Slot of the first batch we answered; -1 until the first batch arrives.
first_slot = -1
#: Slot of the most recent momentum buy we sent; -1 until the first one.
last_momentum_buy_slot = -1


def ceil_div(a, b):
    return (a + b - 1) // b


def sell_value(curve, tokens, tx_fee):
    """Lamports a sell of tokens would net now, after protocol and creator fees."""
    vq = curve.virtual_quote_reserves
    vt = curve.virtual_token_reserves
    quote = tokens * vq // (vt + tokens)
    proto_fee = ceil_div(quote * PROTOCOL_FEE_BPS, BPS)
    creator_fee = ceil_div(quote * CREATOR_FEE_BPS, BPS)
    return quote - proto_fee - creator_fee - tx_fee


def fade_net(tape, slot):
    """Net signed SOL flow over FADE_WINDOW_SLOTS ending at this slot."""
    total = 0
    recent = tape.recent
    while recent and slot - recent[0][0] > FADE_WINDOW_SLOTS:
        recent.pop(0)
    for _, signed in recent:
        total += signed
    return total


def entry_signal(state, mint, tape, slot):
    """True when this curve's tape shows ignition worth one stake."""
    age = slot - tape.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return False
    if tape.buy_trades < MIN_BUY_TRADES or len(tape.buyers) < MIN_BUYERS:
        return False
    if tape.buy_lamports - tape.sell_lamports < MIN_NET_LAMPORTS:
        return False
    if not tape.last_is_buy:
        return False
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    if curve.real_quote_reserves < MIN_RQ_LAMPORTS:
        return False
    if curve.real_quote_reserves > MAX_RQ_LAMPORTS:
        return False
    vq = curve.virtual_quote_reserves
    vt = curve.virtual_token_reserves
    if vq * tape.first_vt * BPS < tape.first_vq * vt * (BPS + MIN_UP_BPS):
        return False
    if vq * tape.first_vt * BPS > tape.first_vq * vt * (BPS + MAX_UP_BPS):
        return False
    if vq * tape.high_vt * BPS < tape.high_vq * vt * NEAR_HIGH_BPS:
        return False
    return True


def pick_probe(state, slot):
    """First liquid fresh curve with positive net flow that we never bought."""
    for mint, tape in tapes.items():
        if tape.complete or tape.entries > 0:
            continue
        if mint in state.positions:
            continue
        age = slot - tape.created_slot
        if age < MIN_AGE_SLOTS or age > PROBE_MAX_AGE_SLOTS:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves < PROBE_MIN_RQ_LAMPORTS:
            continue
        if tape.buy_trades < PROBE_MIN_BUY_TRADES:
            continue
        if tape.buy_lamports <= tape.sell_lamports:
            continue
        vq = curve.virtual_quote_reserves
        vt = curve.virtual_token_reserves
        if vq * tape.high_vt * BPS < tape.high_vq * vt * 8000:
            continue
        return mint, tape
    return None


def on_batch(state, batch):
    """Decide this batch's orders: exits first, then entries, then a probe."""
    global first_slot, last_momentum_buy_slot
    slot = state.slot
    if first_slot < 0:
        first_slot = slot
    tx_fee = state.tx_fee_lamports()
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    max_positions = caps["max_open_positions"]
    orders = []

    # Fold this batch of events into the tapes.
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = CurveTape(
                    event["slot"],
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]),
                )
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            vq = int(event["virtual_quote_reserves"])
            vt = int(event["virtual_token_reserves"])
            if tape is None:
                tape = CurveTape(event["slot"], vq, vt)
                tapes[mint] = tape
            sol_amount = int(event["sol_amount"])
            if event["is_buy"]:
                tape.buy_lamports += sol_amount
                tape.buy_trades += 1
                tape.buyers.add(event["user"])
                tape.recent.append([slot, sol_amount])
                tape.last_is_buy = True
            else:
                tape.sell_lamports += sol_amount
                tape.recent.append([slot, -sol_amount])
                tape.last_is_buy = False
            if vq * tape.high_vt > tape.high_vq * vt:
                tape.high_vq = vq
                tape.high_vt = vt
        else:  # CompleteEvent
            tape = tapes.get(mint)
            if tape is not None:
                tape.complete = True

    # Record filled buys at or above the round-trip bar into covered.
    for fill in batch["fills"]:
        if (
            fill["side"] == "buy"
            and fill["status"] == "filled"
            and int(fill["quote_lamports"]) >= MIN_ROUND_TRIP_LAMPORTS
        ):
            covered.add(fill["mint"])

    free_cash = state.free_cash_lamports()
    slots_free = max_positions - state.committed_position_count()

    # Exits: one decision per held position, sells before any new buys.
    for mint, holding in state.positions.items():
        if len(orders) >= max_orders:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        if tape.entry_slot < 0:
            tape.entry_slot = slot
        tokens = holding.token_amount
        cost = holding.cost_lamports
        value = sell_value(curve, tokens, tx_fee)
        if value <= 0:
            continue
        # Never stack a second sell on a mint whose sell is still in flight:
        # the first sell has not landed yet, so a second one would ask for
        # tokens the position no longer holds once the first fills.
        sell_pending = False
        for pending_order in state.pending.values():
            if pending_order.order["side"] == "sell" and pending_order.order["mint"] == mint:
                sell_pending = True
                break
        if sell_pending:
            continue
        # The market refuses a sell whose quote out exceeds the real quote
        # reserves, so do not spam sells on a curve that has been drained.
        quote_out = tokens * curve.virtual_quote_reserves // (
            curve.virtual_token_reserves + tokens
        )
        if quote_out > curve.real_quote_reserves:
            continue
        if value > tape.peak_value:
            tape.peak_value = value
        sell_all = False
        sell_half = False
        if value * BPS <= cost * STOP_LOSS_BPS:
            sell_all = True
        elif (
            tape.peak_value * BPS >= cost * TRAIL_ARM_BPS
            and value * BPS <= tape.peak_value * TRAIL_DROP_BPS
        ):
            sell_all = True
        elif slot - tape.entry_slot >= (PROBE_HOLD_SLOTS if tape.probe else MAX_HOLD_SLOTS):
            sell_all = True
        elif not tape.half_sold and value * BPS >= cost * TAKE_PROFIT_BPS:
            if TAKE_PROFIT_SELL_ALL:
                sell_all = True
            else:
                sell_half = True
        elif value < cost and fade_net(tape, slot) <= FADE_NET_LAMPORTS:
            sell_all = True
        if sell_all:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": tokens,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }
            )
            free_cash -= tx_fee
        elif sell_half:
            half = tokens // 2
            if half > 0:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": half,
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    }
                )
                tape.half_sold = True
                tape.peak_value = 0
                free_cash -= tx_fee

    # Entries: scan this batch's events in order, one buy per mint.
    seen = set()
    for event in batch["events"]:
        if len(orders) >= max_orders or slots_free <= 0:
            break
        mint = event["mint"]
        if mint in seen:
            continue
        seen.add(mint)
        tape = tapes.get(mint)
        if tape is None or tape.complete or tape.entries > 0:
            continue
        if not entry_signal(state, mint, tape, slot):
            continue
        cap = state.max_buy_lamports(mint)
        amount = STAKE_LAMPORTS if STAKE_LAMPORTS < cap else cap
        if amount < MIN_BUY_LAMPORTS:
            continue
        if free_cash < amount + tx_fee:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        tape.entries += 1
        tape.entry_slot = slot
        tape.peak_value = 0
        tape.half_sold = False
        tape.probe = False
        last_momentum_buy_slot = slot
        slots_free -= 1
        free_cash -= amount + tx_fee

    # Coverage probe: only when momentum has stalled and coverage lags the bar.
    stalled = (
        last_momentum_buy_slot < 0 or slot - last_momentum_buy_slot >= PROBE_STALL_SLOTS
    )
    if (
        len(covered) < PROBE_TARGET
        and slot - first_slot >= PROBE_START_SLOTS
        and stalled
        and len(orders) < max_orders
        and slots_free > 0
    ):
        probe = pick_probe(state, slot)
        if probe is not None:
            mint, tape = probe
            cap = state.max_buy_lamports(mint)
            amount = PROBE_STAKE_LAMPORTS if PROBE_STAKE_LAMPORTS < cap else cap
            if amount >= MIN_BUY_LAMPORTS and free_cash >= amount + tx_fee:
                orders.append(
                    {
                        "side": "buy",
                        "mint": mint,
                        "quote_lamports": amount,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
                tape.entries += 1
                tape.entry_slot = slot
                tape.peak_value = 0
                tape.half_sold = False
                tape.probe = True
                slots_free -= 1
                free_cash -= amount + tx_fee

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
