"""Momentum-sniper paper bot for the pump.fun 6h replay (10 SOL paper).

Thesis: on a bonding curve the only edge a deterministic bot can harvest
in six hours is other people's urgency.  A coin that has already pulled
in real SOL, is being bought by many distinct wallets in the last minute
or two, and is up meaningfully but not yet vertical tends to keep going
for a while; a coin with one whale, no real reserves, or a price already
far off its peak is somebody else's exit liquidity.  So this bot only
snipes coins that pass all of: real reserves in a sane band, broad
distinct-buyer flow, buy-dominated recent volume, and price momentum
that is strong but not exhausted.  It never averages down, never rebuys
a coin it has exited until a long cooldown passes, and treats cash as
the default position: at most five small stakes are ever at risk, each
capped well under the venue's 1%-of-real-reserve order cap.

Exits are mechanical and checked every batch: a hard stop, a trailing
stop once the trade has worked, a take-profit that banks a double
instead of donating it back, a flow-reversal exit when sellers take
over, and a time/staleness stop so capital recycles into fresh coins
(which also keeps the 20-coin round-trip guardrail comfortably fed).
Four losing exits in a row pause new entries and halve stakes: a cold
tape is information, not a challenge.

Deterministic and offline: no clock, no environment, no randomness.
Candidates are sorted by (-score, mint) before any order is placed, so
set/dict iteration order can never leak into the action log.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters ---------------------------------------------------------
MIN_REAL_SOL = 1.2          # real reserves needed before a coin is real
MAX_REAL_SOL = 60.0         # past this the easy multiple is gone
MIN_AGE_SLOTS = 15          # let the first prints settle
MAX_AGE_SLOTS = 4500        # snipe young coins (~30 min), not antiques
MIN_TRADES = 12
MIN_BUYERS = 6              # distinct wallets, not one whale wash-trading
FLOW_WINDOW = 90            # slots of flow that count as "now"
MIN_FLOW_BUY_SOL = 0.30     # absolute buy volume in the flow window
MIN_BUY_SHARE = 0.62        # buys must dominate recent volume
MOM_MIN = 1.25              # price vs ~2 minutes ago: clearly moving
MOM_MAX = 4.0               # ...but not already vertical
PEAK_PROXIMITY = 0.82       # price must still be near its peak
# --- sizing / risk ---------------------------------------------------------
MAX_STAKE_SOL = 0.25
MIN_STAKE_SOL = 0.012       # above the 0.01 SOL round-trip guardrail floor
MAX_ENTRIES_PER_BATCH = 2
CASH_FLOOR_FRAC = 0.35      # keep at least this much of starting cash idle
COOLDOWN_SLOTS = 4000       # no rebuying a coin we already exited
LOSS_STREAK_PAUSE = 4
PAUSE_SLOTS = 1500
# --- exits -----------------------------------------------------------------
HARD_STOP = 0.68            # value/cost at or below this: out, no debate
TRAIL_ARM = 1.35            # peak value/cost that arms the trailing stop
TRAIL_KEEP = 0.72           # exit when value falls to this fraction of peak
TAKE_PROFIT = 2.2           # bank a double-plus instead of round-tripping it
TIME_STOP_SLOTS = 3000      # ~20 minutes is an eternity on a bonding curve
STALE_SLOTS = 600           # no trades for ~4 minutes while held: leave
# --- window shape (6h is roughly 54k slots; first batch is our t0) ---------
RELAX1_ELAPSED = 18000
RELAX2_ELAPSED = 36000
NO_ENTRY_ELAPSED = 48000
FLATTEN_ELAPSED = 50500
GUARDRAIL_COINS = 20


class Coin:
    """Everything remembered about one mint, updated from its events."""

    __slots__ = ("created_slot", "first_price", "peak_price", "last_price",
                 "last_slot", "trades", "buyers", "flow", "prices",
                 "creator", "creator_dumped")

    def __init__(self, slot, price):
        self.creator = None
        self.creator_dumped = False
        self.created_slot = slot
        self.first_price = price
        self.peak_price = price
        self.last_price = price
        self.last_slot = slot
        self.trades = 0
        self.buyers = set()
        self.flow = []    # (slot, signed lamports) recent trades
        self.prices = []  # (slot, price) recent prints


class Sniper:
    def __init__(self):
        self.coins = {}
        self.first_slot = None
        self.bought = set()          # distinct mints ever bought (guardrail)
        self.cooldown_until = {}     # mint -> slot it may be rebought
        self.entry_slot = {}         # mint -> slot position first seen
        self.peak_ratio = {}         # mint -> best value/cost seen while held
        self.pending_sell = set()
        self.loss_streak = 0
        self.pause_until = -1
        self.stake_scale = 1.0

    # -- tape maintenance ---------------------------------------------------
    def _coin(self, mint, slot, price):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(slot, price)
            self.coins[mint] = coin
        return coin

    def record(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = []
        for e in batch["events"]:
            mint = e["mint"]
            vq = int(e.get("virtual_quote_reserves") or 0)
            vt = int(e.get("virtual_token_reserves") or 0)
            price = (vq / vt) if vt > 0 else 0.0
            if e["event"] == "CreateEvent":
                coin = self._coin(mint, e["slot"], price)
                coin.creator = e.get("creator") or e.get("user")
                continue
            if e["event"] != "TradeEvent":
                continue
            coin = self._coin(mint, e["slot"], price)
            if price > 0:
                coin.last_price = price
                coin.peak_price = max(coin.peak_price, price)
                coin.prices.append((e["slot"], price))
            coin.last_slot = e["slot"]
            coin.trades += 1
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            if e.get("is_buy"):
                coin.buyers.add(e.get("user", ""))
                coin.flow.append((e["slot"], amount))
            else:
                coin.flow.append((e["slot"], -amount))
                # The creator selling size is the oldest rug signal on
                # this venue: remember it forever for this mint.
                if (coin.creator is not None
                        and e.get("user") == coin.creator
                        and amount >= int(0.10 * SOL)):
                    coin.creator_dumped = True
            # Trim history to what the filters actually read.
            cutoff = slot - 900
            while coin.flow and coin.flow[0][0] < cutoff:
                coin.flow.pop(0)
            while coin.prices and coin.prices[0][0] < cutoff:
                coin.prices.pop(0)
            touched.append(mint)
        return touched

    # -- helpers ------------------------------------------------------------
    def flow_stats(self, coin, slot):
        buy = sell = 0
        for s, signed in coin.flow:
            if slot - s <= FLOW_WINDOW:
                if signed >= 0:
                    buy += signed
                else:
                    sell -= signed
        return buy, sell

    def momentum(self, coin, slot):
        """Price now vs the print closest to 120 slots ago (or the first)."""
        if coin.last_price <= 0:
            return 1.0
        reference = coin.first_price
        for s, p in coin.prices:
            if s <= slot - 120:
                reference = p
            else:
                break
        if reference <= 0:
            return 1.0
        return coin.last_price / reference

    def value_ratio(self, state, mint):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None or curve is None or pos.cost_lamports <= 0:
            return None
        if curve.virtual_token_reserves <= 0:
            return None
        value = pos.token_amount * curve.virtual_quote_reserves / curve.virtual_token_reserves
        return value / pos.cost_lamports

    # -- main decision ------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        touched = self.record(batch)
        elapsed = slot - (self.first_slot if self.first_slot is not None else slot)
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        orders = []

        # Bookkeeping for held positions.
        for mint in list(self.entry_slot):
            if mint not in state.positions:
                del self.entry_slot[mint]
                self.peak_ratio.pop(mint, None)
                self.pending_sell.discard(mint)
        for mint in state.positions:
            if mint not in self.entry_slot:
                self.entry_slot[mint] = slot
                self.peak_ratio[mint] = 1.0

        # --- exits first, every batch, no exceptions for hope -------------
        for mint in sorted(state.positions):
            if len(orders) >= max_orders or mint in self.pending_sell:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue  # the harness closes completed curves itself
            ratio = self.value_ratio(state, mint)
            if ratio is None:
                continue
            self.peak_ratio[mint] = max(self.peak_ratio.get(mint, 1.0), ratio)
            coin = self.coins.get(mint)
            age = slot - self.entry_slot.get(mint, slot)
            buy, sell = self.flow_stats(coin, slot) if coin else (0, 0)
            reason = (
                ratio <= HARD_STOP
                or (coin is not None and coin.creator_dumped)
                or ratio >= TAKE_PROFIT
                or (self.peak_ratio[mint] >= TRAIL_ARM
                    and ratio <= self.peak_ratio[mint] * TRAIL_KEEP)
                or age >= TIME_STOP_SLOTS
                or (coin is not None and age >= 300
                    and slot - coin.last_slot >= STALE_SLOTS)
                or (age >= 60 and ratio < 1.05 and sell > 2.2 * max(buy, 1)
                    and sell >= int(0.15 * SOL))
                or elapsed >= FLATTEN_ELAPSED
            )
            if reason:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": state.positions[mint].token_amount,
                    "max_slippage_bps": 4000,
                })
                self.pending_sell.add(mint)
                self.cooldown_until[mint] = slot + COOLDOWN_SLOTS
                if ratio < 1.0:
                    self.loss_streak += 1
                    if self.loss_streak >= LOSS_STREAK_PAUSE:
                        self.pause_until = slot + PAUSE_SLOTS
                        self.stake_scale = 0.5
                        self.loss_streak = 0
                else:
                    self.loss_streak = 0
                    self.stake_scale = min(1.0, self.stake_scale * 1.25)
        if orders:
            return orders  # freed slots/cash fund entries from the next batch

        # --- entries --------------------------------------------------------
        if elapsed >= NO_ENTRY_ELAPSED or slot < self.pause_until:
            return []
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        if slots_free <= 0:
            return []
        # Guardrail pressure relaxes the filters, never the risk limits:
        # late in the window with too few distinct coins traded, accept
        # thinner flow rather than rank below every qualifying entry.
        relax = 0
        if elapsed >= RELAX2_ELAPSED and len(self.bought) < GUARDRAIL_COINS:
            relax = 2
        elif elapsed >= RELAX1_ELAPSED and len(self.bought) < GUARDRAIL_COINS - 6:
            relax = 1
        min_real = MIN_REAL_SOL - 0.4 * relax
        min_buyers = MIN_BUYERS - 2 * relax
        min_share = MIN_BUY_SHARE - 0.07 * relax
        mom_min = MOM_MIN - 0.08 * relax

        start_cash = int(state.hello["capital"]["lamports"])
        free = state.free_cash_lamports() - int(start_cash * CASH_FLOOR_FRAC)

        pending_buys = {p.order["mint"] for p in state.pending.values()
                        if p.order["side"] == "buy"}
        scored = []
        for mint in sorted(set(touched)):
            if mint in state.positions or mint in self.pending_sell:
                continue
            if mint in pending_buys:
                continue  # fill not back yet; never stack blind repeats
            if slot < self.cooldown_until.get(mint, -1):
                continue
            coin = self.coins.get(mint)
            curve = state.curves.get(mint)
            if coin is None or curve is None or curve.complete:
                continue
            if coin.creator_dumped:
                continue  # never provide exit liquidity to the creator
            age = slot - coin.created_slot
            if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                continue
            real_sol = curve.real_quote_reserves / SOL
            if real_sol < min_real or real_sol > MAX_REAL_SOL:
                continue
            if coin.trades < MIN_TRADES or len(coin.buyers) < min_buyers:
                continue
            buy, sell = self.flow_stats(coin, slot)
            if buy < MIN_FLOW_BUY_SOL * SOL * (1.0 - 0.25 * relax):
                continue
            share = buy / (buy + sell) if (buy + sell) > 0 else 0.0
            if share < min_share:
                continue
            mom = self.momentum(coin, slot)
            if mom < mom_min or mom > MOM_MAX:
                continue
            if coin.peak_price > 0 and coin.last_price < PEAK_PROXIMITY * coin.peak_price:
                continue
            cap = state.max_buy_lamports(mint)
            if cap < MIN_STAKE_SOL * SOL:
                continue
            score = (mom - 1.0) * share * min(len(coin.buyers), 24) / 24.0
            scored.append((score, mint, cap, share))
        scored.sort(key=lambda item: (-item[0], item[1]))

        for score, mint, cap, share in scored[:MAX_ENTRIES_PER_BATCH]:
            if slots_free <= 0 or len(orders) >= max_orders:
                break
            want = int(MAX_STAKE_SOL * SOL * self.stake_scale * (0.55 + 0.45 * share))
            amount = min(cap * 98 // 100, want, free - tx)
            if amount < MIN_STAKE_SOL * SOL:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": 2000,
            })
            self.bought.add(mint)
            free -= amount + tx
            slots_free -= 1
        return orders


def main():
    bot = Sniper()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
