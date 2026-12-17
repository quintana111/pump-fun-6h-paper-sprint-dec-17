"""Strong-flow continuous ladder bot for the Pump.fun 6H Paper Sprint (Dec 17).

Protocol: agent-fun/replay/v2 (Python 3.13, standard library only). The kit shim
vendor/makefun_bot.py owns the wire; this file owns the strategy.

Strategy, in short:
  * Enter young mints (<=30,000 slots old) whose price has risen +6%..+60% from
    first seen, with >=4 trades and strong buy flow over the last 25 trades
    (>=5 buys of >=0.15 SOL, buy volume >=4x sell volume).
  * Size 0.40 SOL per entry, capped at 1% of the mint's real reserves.
  * While a position is up >=+10% and flow stays buy-dominated, add the
    fixed 0.40 SOL target every batch (pyramid), still capped at 1% of the
    mint's real reserves. Banking 10% of the tokens while up >=+30% never
    blocks an add: only a pending FULL exit blocks adding, a pending
    partial bank does not, so a fast riser is bought and banked in the
    same batch.
  * Exits: stop loss -8%, price-based trailing stop (armed once the price
    is +25% above entry, exit on a 10% pullback from the peak price — the
    price peak, not the position value, so pyramid adds cannot dilute the
    stop), stale exit after 8,000 slots while up less than +40%.
  * A stop-loss exit frees the mint for re-entry (the one-entry rule only
    bars re-entering a mint that is still held or exited in profit).
  * One entry per mint, at most 5 new entries per batch, no new entries after
    first slot + 90,000. Deterministic: no clock, no randomness, no network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry gate -------------------------------------------------------------
MAX_AGE_SLOTS = 30_000
MIN_TRADES = 4
MIN_RISE = 0.06
MAX_RISE = 0.60
FLOW_WINDOW = 25
MIN_BIG_BUYS = 5
BIG_BUY_LAMPORTS = 150_000_000          # 0.15 SOL
FLOW_BUY_SELL_RATIO = 4.0
TARGET_SOL_LAMPORTS = 400_000_000       # 0.40 SOL per entry / add
MIN_BUY_LAMPORTS = 20_000_000           # 0.02 SOL
MAX_NEW_PER_BATCH = 5
ENTRY_CUTOFF_SLOTS = 90_000

# --- position management ----------------------------------------------------
ADD_AT_PNL = 0.10
BANK_AT_PNL = 0.30
BANK_FRACTION_NUM = 1
BANK_FRACTION_DEN = 10
STOP_LOSS = -0.08
TRAIL_ARM = 0.25          # price must be +25% above entry before trailing arms
TRAIL_PULLBACK = 0.10     # exit on a 10% pullback from the peak PRICE
STALE_SLOTS = 8_000
STALE_MAX_PNL = 0.40

CURVE_FEE = 0.0125
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 10_000


class Tape:
    """Per-mint rolling tape: creation slot, first-seen price, last 25 trades."""

    __slots__ = ("created_slot", "first_price", "trades", "trade_count")

    def __init__(self, created_slot):
        self.created_slot = created_slot
        self.first_price = None
        self.trades = []          # (slot, is_buy, sol_lamports) newest last, max 25
        self.trade_count = 0

    def add_trade(self, slot, is_buy, sol_lamports, price):
        if self.first_price is None:
            self.first_price = price
        self.trades.append((slot, is_buy, sol_lamports))
        if len(self.trades) > FLOW_WINDOW:
            del self.trades[0]
        self.trade_count += 1

    def flow(self):
        """(big buys >= 0.15 SOL, buy volume, sell volume) over the last 25 trades."""
        big_buys = 0
        buy_vol = 0
        sell_vol = 0
        for _slot, is_buy, sol in self.trades:
            if is_buy:
                buy_vol += sol
                if sol >= BIG_BUY_LAMPORTS:
                    big_buys += 1
            else:
                sell_vol += sol
        return big_buys, buy_vol, sell_vol


class Held:
    """Per-position state the harness does not keep for us."""

    __slots__ = ("opened_slot", "peak_value_sol", "invested_lamports",
                 "entry_price", "peak_price")

    def __init__(self, opened_slot, invested_lamports, entry_price=0.0):
        self.opened_slot = opened_slot
        self.peak_value_sol = 0.0
        self.invested_lamports = invested_lamports
        self.entry_price = entry_price
        self.peak_price = entry_price


tapes = {}          # mint -> Tape, insertion order
held = {}           # mint -> Held, insertion order
entered = set()     # mints that already had their one entry
first_slot = None   # slot of the first batch seen


def price_of(vq, vt):
    if vt <= 0:
        return 0.0
    return vq / vt


def position_value_sol(tokens, vq, vt, tx_fee_lamports):
    """SOL received selling `tokens` into the curve now, curve fee and one tx fee off."""
    if tokens <= 0 or vt <= 0:
        return 0.0
    gross = tokens * vq / (vt + tokens)
    return gross / LAMPORTS_PER_SOL * (1.0 - CURVE_FEE) - tx_fee_lamports / LAMPORTS_PER_SOL


def on_batch(state, batch):
    global first_slot
    now = batch["slot"]
    if first_slot is None:
        first_slot = now

    tx_fee = state.tx_fee_lamports()
    cap_orders = state.hello["caps"]["max_orders_per_batch"]
    orders = []

    # Pending orders by mint/side, so we never double-send on one mint.
    # `exiting` marks mints with a pending FULL exit: only those block an
    # add. A pending partial bank must NOT block adds, or a fast riser is
    # never pyramided (the bank fires every batch while up >= +30%).
    pending_buy = set()
    pending_sell = set()
    exiting = set()
    for po in state.pending.values():
        if po.order["side"] == "buy":
            pending_buy.add(po.order["mint"])
        else:
            pending_sell.add(po.order["mint"])
            pos0 = state.positions.get(po.order["mint"])
            if (pos0 is not None and "token_amount" in po.order
                    and int(po.order["token_amount"]) >= int(pos0.token_amount)):
                exiting.add(po.order["mint"])

    # Latest reserves per mint from this batch's marks (else the curve's).
    marks = {}
    for m in batch["marks"]:
        marks[m["mint"]] = m

    # Fold this batch's events into the tapes.
    traded = []
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        if kind == "CreateEvent":
            tape = tapes.get(mint)
            if tape is None:
                tapes[mint] = Tape(e["slot"])
            elif tape.created_slot is None:
                tape.created_slot = e["slot"]
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = Tape(None)
                tapes[mint] = tape
            sol = int(e["sol_amount"])
            price = price_of(int(e["virtual_quote_reserves"]),
                             int(e["virtual_token_reserves"]))
            tape.add_trade(e["slot"], bool(e["is_buy"]), sol, price)
            traded.append(mint)

    def reserves(mint):
        """(vq, vt) latest known for a mint, marks preferred."""
        m = marks.get(mint)
        if m is not None:
            return int(m["virtual_quote_reserves"]), int(m["virtual_token_reserves"])
        curve = state.curves.get(mint)
        if curve is None:
            return 0, 0
        return curve.virtual_quote_reserves, curve.virtual_token_reserves

    # --- 1. Exits and partial banks for held positions ----------------------
    for mint, h in list(held.items()):
        if len(orders) >= cap_orders:
            break
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            # Position gone and nothing pending: forget it.
            if mint not in pending_buy and mint not in pending_sell:
                del held[mint]
            continue
        if curve is None or curve.complete:
            continue
        if mint in pending_sell:
            continue
        tokens = int(pos.token_amount)
        if tokens <= 0:
            continue
        cost_sol = int(pos.cost_lamports) / LAMPORTS_PER_SOL
        if cost_sol <= 0:
            continue
        vq, vt = reserves(mint)
        value = position_value_sol(tokens, vq, vt, tx_fee)
        pnl = value / cost_sol - 1.0
        if value > h.peak_value_sol:
            h.peak_value_sol = value
        price = price_of(vq, vt)
        if price > h.peak_price:
            h.peak_price = price

        # Full exits first: stop loss, price trailing stop, stale.
        # The trailing stop is on PRICE, not position value: pyramid adds
        # raise both tokens and cost, so a value-based peak keeps being
        # reset by the adds and the stop fires far too late (graded: a
        # winner ridden into a -1.6 SOL loss). Price cannot be diluted.
        exit_now = False
        stopped_out = False
        if pnl <= STOP_LOSS:
            exit_now = True
            stopped_out = True
        elif (h.entry_price > 0 and h.peak_price >= h.entry_price * (1.0 + TRAIL_ARM)
                and price <= h.peak_price * (1.0 - TRAIL_PULLBACK)):
            exit_now = True
        elif now - h.opened_slot > STALE_SLOTS and pnl < STALE_MAX_PNL:
            exit_now = True
        if exit_now:
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            pending_sell.add(mint)
            exiting.add(mint)
            if stopped_out:
                # A stop-out frees the mint: it may have been entered too
                # early, and a later, better-confirmed entry is allowed.
                entered.discard(mint)
            continue

        # Partial bank: sell 10% of the tokens while up >= +30%.
        if pnl >= BANK_AT_PNL:
            bank_tokens = tokens * BANK_FRACTION_NUM // BANK_FRACTION_DEN
            if bank_tokens > 0:
                orders.append({"side": "sell", "mint": mint, "token_amount": bank_tokens,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                pending_sell.add(mint)

    # --- 2. Pyramid adds ----------------------------------------------------
    # A pending partial bank does NOT block an add; only a pending full exit
    # (or a pending buy) does, so adds fire on the same batch as a bank.
    free = state.free_cash_lamports()
    for mint, h in list(held.items()):
        if len(orders) >= cap_orders:
            break
        if mint in pending_buy or mint in exiting:
            continue
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None or curve is None or curve.complete:
            continue
        tokens = int(pos.token_amount)
        if tokens <= 0:
            continue
        cost_sol = int(pos.cost_lamports) / LAMPORTS_PER_SOL
        if cost_sol <= 0:
            continue
        vq, vt = reserves(mint)
        value = position_value_sol(tokens, vq, vt, tx_fee)
        pnl = value / cost_sol - 1.0
        if pnl < ADD_AT_PNL:
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        _big, buy_vol, sell_vol = tape.flow()
        if buy_vol <= sell_vol:
            continue
        # Fixed target size, capped at 1% of real reserves (which grows as
        # the mint's reserves grow). No PnL multiplier: scaling adds up was
        # graded far worse (-3.04 SOL) — it piles size into a position whose
        # value-based stop is diluted by the adds themselves.
        amount = min(TARGET_SOL_LAMPORTS, state.max_buy_lamports(mint))
        if amount > free - tx_fee:
            amount = free - tx_fee
        if amount < MIN_BUY_LAMPORTS:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        pending_buy.add(mint)
        free -= amount + tx_fee
        h.invested_lamports += amount

    # --- 3. New entries -----------------------------------------------------
    if now <= first_slot + ENTRY_CUTOFF_SLOTS:
        new_entries = 0
        slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        for mint in traded:
            if len(orders) >= cap_orders or new_entries >= MAX_NEW_PER_BATCH:
                break
            if slots_left <= 0:
                break
            if mint in entered or mint in held:
                continue
            if mint in pending_buy or mint in pending_sell:
                continue
            if mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tape = tapes.get(mint)
            if tape is None or tape.created_slot is None:
                continue
            if now - tape.created_slot > MAX_AGE_SLOTS:
                continue
            if tape.trade_count < MIN_TRADES:
                continue
            if tape.first_price is None or tape.first_price <= 0:
                continue
            vq, vt = reserves(mint)
            price = price_of(vq, vt)
            if price <= 0:
                continue
            rise = price / tape.first_price - 1.0
            if rise < MIN_RISE or rise > MAX_RISE:
                continue
            big_buys, buy_vol, sell_vol = tape.flow()
            if big_buys < MIN_BIG_BUYS:
                continue
            if buy_vol < FLOW_BUY_SELL_RATIO * sell_vol:
                continue
            amount = min(TARGET_SOL_LAMPORTS, state.max_buy_lamports(mint))
            if amount > free - tx_fee:
                amount = free - tx_fee
            if amount < MIN_BUY_LAMPORTS:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            pending_buy.add(mint)
            free -= amount + tx_fee
            slots_left -= 1
            new_entries += 1
            entered.add(mint)
            held[mint] = Held(now, amount, price)

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
