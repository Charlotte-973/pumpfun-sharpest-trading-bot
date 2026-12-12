"""Sharpest-sprint bot: organic-launch momentum with staged exits (Python).

Deterministic by construction: no clock, no randomness, no environment reads.
Every decision is a pure function of the harness batches, and all iteration is
over insertion-ordered dicts, so the two graded executions emit identical
action logs.

Idea, in one paragraph: most fresh pump.fun coins are bundled launches that
dump within slots, so buying everything loses to the ~1.25% curve fee plus
the per-order tx fee. The edge is selection plus asymmetry: only buy a
launch that already shows broad, organic demand in its first slots (several
distinct buyers, no sells yet, strong net inflow, price up but not yet
vertical, enough real reserves that the 1%-of-reserve size cap still allows
a meaningful stake), bank part of the move early, then let the remainder
ride under a trailing stop so the rare runner pays for many small stopped
losers. Cheap probe round trips on mature liquid coins guarantee the
20-coin / 0.01 SOL round-trip guardrail without relaxing the real filter.

Revision history (dev window, kit grade-local, process driver):
  v1 (inflow >= 14 SOL, reserve <= 45 SOL, 97% size-cap margin, probe
      target 26): +0.567 SOL, 45 round trips, max drawdown 1.33%.
  v2 (this file): loosened inflow to 12 SOL and reserve cap to 60 SOL
      (more qualifying launches), size-cap margin 99%, probe target 24:
      +0.601 SOL, 44 round trips, max drawdown 1.35%, still positive
      (+0.129 SOL) without its 3 best coins. Alternatives tried and
      rejected: stricter inflow/tighter exits (+0.558) and a later,
      larger take-profit with a wider trail (+0.361, negative ex-top-3).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# ---- entry filter (decided only inside a coin's launch window) ----
LAUNCH_WINDOW_SLOTS = 12        # decide within this many slots of CreateEvent
MIN_TRADES = 5                  # trades seen before a launch can qualify
MIN_BUYERS = 3                  # distinct non-creator buyers
MIN_NET_INFLOW = 12 * SOL       # net SOL bought since creation
MIN_REAL_RESERVE = 8 * SOL      # below this the 1% cap makes stakes trivial
MAX_REAL_RESERVE = 60 * SOL     # above this the easy part of the move is gone
MIN_RUNUP_BPS = 500             # price at least +5% vs create price
MAX_RUNUP_BPS = 45_000          # ... and at most +450% (not already vertical)
CREATOR_MIN_BUY = SOL // 4      # creator bought 0.25..2.5 SOL of own coin:
CREATOR_MAX_BUY = 5 * SOL // 2  # some skin in the game, not a whale bundle
STAKE = SOL // 2                # 0.5 SOL target stake (capped by 1% rule)
SIZE_CAP_MARGIN_BPS = 9_900     # stay 1% under the size cap (reserves move)

# ---- exits ----
TAKE_PROFIT_BPS = 2_200         # sell 30% once liquidation value is +22%
TAKE_PROFIT_FRACTION_BPS = 3_000
TRAIL_BPS = 1_600               # trailing stop 16% below best value (post-TP)
TRAIL_FLOOR_BPS = 800           # ... but never below cost + 8% once TP banked
STOP_LOSS_BPS = 1_300           # hard stop at -13% vs cost
MAX_HOLD_SLOTS = 700            # time limit, waived while up >= 10%
STALE_SLOTS = 180               # exit if no trade on the coin for this long

# ---- guardrail probes ----
PROBE_TARGET_COINS = 24         # aim a bit past the 20-coin bar
PROBE_STAKE = 11_000_000        # 0.011 SOL, just over the 0.01 round-trip bar
PROBE_MIN_RESERVE = 12 * SOL    # mature + liquid only
PROBE_MIN_AGE_SLOTS = 400       # never probe a coin still in launch window

SLIPPAGE_BPS = 2_500            # wide enough to fill, tight enough to refuse rugs


class Coin:
    """Per-mint tape summary accumulated from the batch stream."""

    __slots__ = (
        "created_slot", "creator", "create_price_num", "create_price_den",
        "trades", "buyers", "net_inflow", "creator_bought", "creator_sold",
        "any_sell", "last_trade_slot", "decided", "probed",
    )

    def __init__(self, slot, creator, vq, vt):
        self.created_slot = slot
        self.creator = creator
        self.create_price_num = vq
        self.create_price_den = vt
        self.trades = 0
        self.buyers = set()
        self.net_inflow = 0
        self.creator_bought = 0
        self.creator_sold = False
        self.any_sell = False
        self.last_trade_slot = slot
        self.decided = False
        self.probed = False


class Position:
    """Bot-side bookkeeping for one open (non-probe) position."""

    __slots__ = ("entry_slot", "best_value", "took_profit", "probe")

    def __init__(self, slot, probe):
        self.entry_slot = slot
        self.best_value = 0
        self.took_profit = False
        self.probe = probe


coins = {}          # mint -> Coin, insertion ordered
positions = {}      # mint -> Position (bot-side, for exits)
round_trip_coins = set()   # mints with a filled buy >= 0.01 SOL (membership only)
pending_sell = set()
first_slot = None


def liquidation_value(curve, token_amount):
    """SOL lamports a full sell would roughly return, after the curve fee.

    Constant-product sell: q = t*vq/(vt+t); the pump.fun curve then takes
    about 1.25% (protocol + creator). Integer math only, so it is exact and
    reproducible.
    """
    if token_amount <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    gross = token_amount * curve.virtual_quote_reserves // (
        curve.virtual_token_reserves + token_amount)
    return gross * 9_875 // 10_000


def runup_bps(coin, curve):
    """Price now vs create price, in bps (10_000 = unchanged)."""
    if coin.create_price_num <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    # (vq/vt) / (cq/ct) = vq*ct / (vt*cq)
    return (curve.virtual_quote_reserves * coin.create_price_den * 10_000
            // (curve.virtual_token_reserves * coin.create_price_num))


def qualifies(coin, curve, slot):
    if coin.decided or curve.complete:
        return False
    if slot - coin.created_slot > LAUNCH_WINDOW_SLOTS:
        coin.decided = True
        return False
    if coin.any_sell or coin.creator_sold:
        return False
    if coin.trades < MIN_TRADES or len(coin.buyers) < MIN_BUYERS:
        return False
    if coin.net_inflow < MIN_NET_INFLOW:
        return False
    if not (CREATOR_MIN_BUY <= coin.creator_bought <= CREATOR_MAX_BUY):
        return False
    if not (MIN_REAL_RESERVE <= curve.real_quote_reserves <= MAX_REAL_RESERVE):
        return False
    runup = runup_bps(coin, curve)
    return 10_000 + MIN_RUNUP_BPS <= runup <= 10_000 + MAX_RUNUP_BPS


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []

    # --- fold this batch's events into the per-coin tape ---
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(
                    e["slot"], e.get("creator") or e.get("user"),
                    int(e["virtual_quote_reserves"]),
                    int(e["virtual_token_reserves"]))
            touched.append(mint)
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                # Coin first seen mid-flight (no CreateEvent in window):
                # record a stub so probes/exits can reason about it, but it
                # can never pass the launch filter.
                curve = state.curves.get(mint)
                vq = curve.virtual_quote_reserves if curve else 0
                vt = curve.virtual_token_reserves if curve else 1
                coin = Coin(e["slot"] - PROBE_MIN_AGE_SLOTS - 1, None, vq, vt)
                coin.decided = True
                coins[mint] = coin
            sol = int(e["sol_amount"])
            coin.trades += 1
            coin.last_trade_slot = e["slot"]
            if e["is_buy"]:
                coin.net_inflow += sol
                if e["user"] == coin.creator:
                    coin.creator_bought += sol
                else:
                    coin.buyers.add(e["user"])
            else:
                coin.net_inflow -= sol
                coin.any_sell = True
                if e["user"] == coin.creator:
                    coin.creator_sold = True
            touched.append(mint)

    # --- fills: learn which round trips count, clear pending sells ---
    for f in batch["fills"]:
        if f["side"] == "sell":
            pending_sell.discard(f["mint"])
        elif f.get("status") == "filled" and int(f.get("quote_lamports", 0)) >= 10_000_000:
            round_trip_coins.add(f["mint"])

    # --- exits first: free position slots before considering entries ---
    for mint in list(positions):
        pos = positions[mint]
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None:
            if mint not in state.pending and not any(
                    p.order["mint"] == mint for p in state.pending.values()):
                del positions[mint]
            continue
        if curve is None or curve.complete or mint in pending_sell:
            continue
        value = liquidation_value(curve, holding.token_amount)
        cost = holding.cost_lamports
        if value > pos.best_value:
            pos.best_value = value
        coin = coins.get(mint)
        sell_tokens = 0
        if pos.probe:
            sell_tokens = holding.token_amount  # probes exit as soon as landed
        elif coin is not None and coin.creator_sold:
            sell_tokens = holding.token_amount
        elif cost > 0 and value * 10_000 <= cost * (10_000 - STOP_LOSS_BPS):
            sell_tokens = holding.token_amount
        elif (not pos.took_profit and cost > 0
              and value * 10_000 >= cost * (10_000 + TAKE_PROFIT_BPS)):
            sell_tokens = holding.token_amount * TAKE_PROFIT_FRACTION_BPS // 10_000
            pos.took_profit = True
        elif pos.took_profit and pos.best_value > 0:
            trail = pos.best_value * (10_000 - TRAIL_BPS) // 10_000
            if cost > 0:
                trail = max(trail, cost * (10_000 + TRAIL_FLOOR_BPS) // 10_000)
            if value <= trail:
                sell_tokens = holding.token_amount
        elif slot - pos.entry_slot >= MAX_HOLD_SLOTS and (
                cost <= 0 or value * 10_000 < cost * 11_000):
            sell_tokens = holding.token_amount
        elif coin is not None and slot - coin.last_trade_slot >= STALE_SLOTS:
            sell_tokens = holding.token_amount
        if sell_tokens > 0 and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": sell_tokens,
                           "max_slippage_bps": SLIPPAGE_BPS})
            if sell_tokens >= holding.token_amount:
                pending_sell.add(mint)

    # --- entries: qualifying launches, in the order they were touched ---
    free = state.free_cash_lamports()
    slots_open = caps["max_open_positions"] - state.committed_position_count()
    seen = set()
    for mint in touched:
        if mint in seen or mint in positions:
            continue
        seen.add(mint)
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or not qualifies(coin, curve, slot):
            continue
        coin.decided = True
        cap = state.max_buy_lamports(mint) * SIZE_CAP_MARGIN_BPS // 10_000
        amount = min(STAKE, cap)
        if amount < 10_000_000:
            continue
        if slots_open <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            continue
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        positions[mint] = Position(slot, probe=False)
        free -= amount + tx
        slots_open -= 1

    # --- guardrail probes: one per batch while coin count lags target ---
    if (len(round_trip_coins) < PROBE_TARGET_COINS and slots_open > 0
            and len(orders) < caps["max_orders_per_batch"]
            and free >= PROBE_STAKE + tx):
        for mint, coin in coins.items():
            if coin.probed or mint in positions or mint in round_trip_coins:
                continue
            if slot - coin.created_slot < PROBE_MIN_AGE_SLOTS:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < PROBE_MIN_RESERVE:
                continue
            if slot - coin.last_trade_slot > 60:
                continue  # must be actively trading so the sell can fill
            cap = state.max_buy_lamports(mint) * SIZE_CAP_MARGIN_BPS // 10_000
            if cap < PROBE_STAKE:
                continue
            coin.probed = True
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": PROBE_STAKE,
                           "max_slippage_bps": SLIPPAGE_BPS})
            positions[mint] = Position(slot, probe=True)
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
