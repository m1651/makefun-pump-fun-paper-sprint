"""Pump.fun paper sprint bot: momentum entries, disciplined exits.

Strategy in one paragraph: watch every mint that trades, keep a short
price/reserve history per mint, and buy young bonding curves that are
already moving -- real reserves of a few SOL, a healthy trade count,
price up over the last few hundred slots and up from first sight but
not yet parabolic, reserves still growing. Stake scales with signal
strength and with the 1%-of-reserves order cap, so liquid curves get
bigger bets and thin ones stay small. Exits are mechanical: take
profit, stop loss, a trailing stop once a trade is meaningfully green,
and a time stop for trades that go nowhere. Because the guardrail
needs round trips on at least 20 distinct mints, the bot tracks its
round-trip pace against elapsed slots and progressively relaxes entry
criteria into small probe trades if it falls behind, stops opening
late, and force-sells before the window ends. Everything is
deterministic: no clock, no environment, no unseeded randomness, and
candidates are ranked by an explicit score with mint as tie-break.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402  (vendored shim from the kit)

LAMPORTS = 1_000_000_000  # lamports per SOL

# --- entry filters (normal trades) ---
MIN_REAL_QUOTE = 2_500_000_000      # >= 2.5 SOL real reserves to enter
MAX_REAL_QUOTE = 80_000_000_000     # skip curves about to complete (~85)
MIN_TRADES = 25                     # TradeEvents seen on the curve
MIN_AGE_SLOTS = 20                  # let a curve print some history first
MAX_AGE_SLOTS = 9_000               # young-ish: ~1h at 0.4s/slot
MIN_RUNUP = 1.10                    # price >= 1.10x first-seen price
MAX_RUNUP = 5.0                     # ...but not already parabolic
MOMENTUM_LOOKBACK = 300             # slots back for the momentum sample
MIN_MOMENTUM = 0.08                 # >= +8% over the lookback window
MIN_RESERVE_GROWTH = 0.04           # real reserves up >= 4% over window
MAX_OFF_PEAK = 0.12                 # price within 12% of recent peak
STALE_SLOTS = 300                   # candidate must have traded recently

# --- stakes ---
MIN_STAKE = 11_000_000              # 0.011 SOL: above the 0.01 round-trip bar
BASE_STAKE = 80_000_000             # 0.08 SOL before strength scaling
MAX_STAKE = 380_000_000             # 0.38 SOL ceiling for the best signals
PROBE_STAKE = 16_000_000            # 0.016 SOL guardrail probe
CASH_RESERVE = 300_000_000          # keep 0.3 SOL unspent
BUY_SLIPPAGE_BPS = 400
SELL_SLIPPAGE_BPS = 800

# --- exits ---
TAKE_PROFIT = 0.42                  # sell at +42% vs entry
STOP_LOSS = -0.18                   # sell at -18% vs entry
TRAIL_ARM = 0.18                    # trailing stop arms at +18%
TRAIL_GIVEBACK = 0.13               # sell if 13% below peak once armed
TIME_STOP_SLOTS = 2_400             # held this long without progress: out
TIME_STOP_MIN_GAIN = 0.05           # "progress" means at least +5%
PROBE_TAKE_PROFIT = 0.14            # probes cycle fast to bank round trips
PROBE_STOP_LOSS = -0.10
PROBE_TIME_STOP = 900

# --- guardrail pacing / end of window (elapsed slots from first batch) ---
ROUND_TRIP_TARGET = 24              # aim above the 20-mint bar for buffer
RELAX1_SLOT = 15_000                # start relaxing if behind pace
RELAX2_SLOT = 32_000                # relax harder
RELAX3_SLOT = 44_000                # near-desperate probes
NO_NEW_SLOT = 50_000                # no new non-probe entries after this
FORCE_SELL_SLOT = 52_500            # flatten everything before the end
PACE_DEADLINE = 45_000              # round trips should be done by here

# --- drawdown guard (equity in lamports, start is 10 SOL) ---
HALVE_BELOW = 7_000_000_000
PROBE_ONLY_BELOW = 5_500_000_000

MAX_POSITIONS = 5
MAX_ORDERS = 16


class Obs:
    """Per-mint observation history built from batch events."""

    __slots__ = (
        "first_slot", "first_price", "samples", "peak_price",
        "entry_slot", "entry_price", "stake", "probe", "last_seen",
    )

    def __init__(self, slot, price):
        self.first_slot = slot
        self.first_price = price
        self.samples = []       # list of (slot, price, real_quote, trades)
        self.peak_price = price
        self.entry_slot = None
        self.entry_price = None
        self.stake = 0
        self.probe = False
        self.last_seen = slot


class Bot:
    def __init__(self):
        self.first_slot = None
        self.obs = {}           # mint -> Obs
        self.sent_buy = set()   # mints we ever sent a buy for (no re-entry)
        self.round_trips = set()  # distinct mints with a counted round trip
        self.prev_held = {}     # mint -> cost_lamports, last batch snapshot
        self.hello = None
        self.recent = {}        # mint -> last slot seen, oldest first
        self.last_entry_scan = -10 ** 9
        self.last_prune = -10 ** 9

    # -- helpers ------------------------------------------------------
    @staticmethod
    def price_of(curve):
        vt = getattr(curve, "virtual_token_reserves", 0) or 0
        vq = getattr(curve, "virtual_quote_reserves", 0) or 0
        if vt <= 0 or vq <= 0:
            return None
        return vq / vt

    def observe(self, state, mint, slot):
        curve = state.curves.get(mint)
        if curve is None:
            return None
        price = self.price_of(curve)
        if price is None:
            return None
        ob = self.obs.get(mint)
        if ob is None:
            ob = Obs(slot, price)
            self.obs[mint] = ob
        ob.last_seen = slot
        # Keep an insertion-ordered index of recently active mints so the
        # entry scan never walks every mint ever seen.
        self.recent.pop(mint, None)
        self.recent[mint] = slot
        if price > ob.peak_price and mint in state.positions:
            ob.peak_price = price
        samples = ob.samples
        if not samples or slot - samples[-1][0] >= 10:
            samples.append((slot, price,
                            getattr(curve, "real_quote_reserves", 0) or 0,
                            getattr(curve, "trades", 0) or 0))
            # Keep roughly the last 4,000 slots of history.
            while samples and slot - samples[0][0] > 4_000:
                samples.pop(0)
            if len(samples) > 160:
                del samples[: len(samples) - 160]
        return ob

    @staticmethod
    def reference_sample(ob, slot):
        """Sample closest to MOMENTUM_LOOKBACK slots ago, if usable."""
        target = slot - MOMENTUM_LOOKBACK
        best = None
        for sample in ob.samples:
            age = slot - sample[0]
            if age < 80 or age > 1_200:
                continue
            if best is None or abs(sample[0] - target) < abs(best[0] - target):
                best = sample
        return best

    def equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            curve = state.curves.get(mint)
            price = self.price_of(curve) if curve is not None else None
            if price is not None:
                total += int(holding.token_amount * price)
            else:
                total += holding.cost_lamports
        return total

    # -- exits --------------------------------------------------------
    def exit_orders(self, state, slot, elapsed, pending_mints):
        orders = []
        for mint in sorted(state.positions):
            if mint in pending_mints:
                continue  # an order is already in flight for this mint
            holding = state.positions[mint]
            if holding.token_amount <= 0:
                continue
            curve = state.curves.get(mint)
            price = self.price_of(curve) if curve is not None else None
            ob = self.obs.get(mint)
            if ob is None:
                ob = self.observe(state, mint, slot)
            if ob is not None and ob.entry_slot is None:
                ob.entry_slot = slot
                if price is not None:
                    ob.peak_price = max(ob.peak_price, price)
            if price is not None and ob is not None and price > ob.peak_price:
                ob.peak_price = price

            entry_price = None
            if holding.token_amount > 0 and holding.cost_lamports > 0:
                entry_price = holding.cost_lamports / holding.token_amount
            elif ob is not None:
                entry_price = ob.entry_price

            sell = False
            if elapsed >= FORCE_SELL_SLOT:
                sell = True
            elif curve is not None and getattr(curve, "complete", False):
                sell = True
            elif price is not None and entry_price:
                gain = price / entry_price - 1.0
                probe = bool(ob and ob.probe)
                take = PROBE_TAKE_PROFIT if probe else TAKE_PROFIT
                stop = PROBE_STOP_LOSS if probe else STOP_LOSS
                if gain >= take or gain <= stop:
                    sell = True
                elif (not probe and ob is not None and ob.peak_price > 0
                      # Arm on the PEAK gain, not the current gain: a
                      # position that peaked green then gapped down must
                      # still trail out instead of riding to the stop.
                      and ob.peak_price / entry_price - 1.0 >= TRAIL_ARM
                      and price <= ob.peak_price * (1.0 - TRAIL_GIVEBACK)):
                    sell = True
                elif ob is not None and ob.entry_slot is not None:
                    held = slot - ob.entry_slot
                    limit = PROBE_TIME_STOP if probe else TIME_STOP_SLOTS
                    if held >= limit and gain < TIME_STOP_MIN_GAIN:
                        sell = True
            if sell:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": int(holding.token_amount),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                if holding.cost_lamports >= 10_000_000:
                    self.round_trips.add(mint)
        return orders

    # -- entries ------------------------------------------------------
    def candidate_score(self, state, mint, slot, relax):
        """Return (score, is_probe) or None if the mint is not buyable."""
        curve = state.curves.get(mint)
        ob = self.obs.get(mint)
        if curve is None or ob is None or getattr(curve, "complete", False):
            return None
        if slot - ob.last_seen > STALE_SLOTS:
            return None
        price = self.price_of(curve)
        if price is None or ob.first_price <= 0:
            return None
        real_quote = getattr(curve, "real_quote_reserves", 0) or 0
        trades = getattr(curve, "trades", 0) or 0
        created = getattr(curve, "created_slot", None)
        age = slot - created if created is not None else slot - ob.first_slot
        runup = price / ob.first_price
        ref = self.reference_sample(ob, slot)
        momentum = (price / ref[1] - 1.0) if ref and ref[1] > 0 else None
        reserve_growth = None
        if ref and ref[2] > 0:
            reserve_growth = real_quote / ref[2] - 1.0
        recent_peak = max((s[1] for s in ob.samples if slot - s[0] <= 600),
                          default=price)
        off_peak = 1.0 - price / recent_peak if recent_peak > 0 else 1.0

        if relax == 0:
            # Full-strength momentum entry.
            if not (MIN_REAL_QUOTE <= real_quote <= MAX_REAL_QUOTE):
                return None
            if trades < MIN_TRADES or not (MIN_AGE_SLOTS <= age <= MAX_AGE_SLOTS):
                return None
            if not (MIN_RUNUP <= runup <= MAX_RUNUP):
                return None
            if momentum is None or momentum < MIN_MOMENTUM:
                return None
            if reserve_growth is None or reserve_growth < MIN_RESERVE_GROWTH:
                return None
            if off_peak > MAX_OFF_PEAK:
                return None
            probe = False
        else:
            # Guardrail probe: liquidity and youth first, momentum optional
            # and weaker the later it gets.
            floors = {1: 1_800_000_000, 2: 1_300_000_000, 3: 1_150_000_000}
            min_mom = {1: 0.02, 2: -0.05, 3: -0.20}
            if real_quote < floors[relax] or real_quote > MAX_REAL_QUOTE:
                return None
            if trades < (12 if relax == 1 else 5):
                return None
            if age > (16_000 if relax == 1 else 30_000):
                return None
            if runup > 8.0 or off_peak > 0.30:
                return None
            if momentum is not None and momentum < min_mom[relax]:
                return None
            probe = True

        # Strength score: momentum and reserve growth dominate, liquidity
        # and trade flow support, extreme run-up is penalised.
        score = 0.0
        if momentum is not None:
            score += min(momentum, 0.60) * 3.0
        if reserve_growth is not None:
            score += min(reserve_growth, 0.60) * 1.5
        score += min(real_quote / LAMPORTS, 40.0) / 40.0 * 0.8
        score += min(trades, 400) / 400.0 * 0.5
        if runup > 2.5:
            score -= (runup - 2.5) * 0.15
        score -= off_peak * 1.0
        return score, probe

    def entry_orders(self, state, slot, elapsed, pending_mints, slots_free):
        if slots_free <= 0 or elapsed >= FORCE_SELL_SLOT:
            return []
        # How far behind the round-trip pace are we?
        in_flight = len(state.positions) + sum(
            1 for p in state.pending.values()
            if isinstance(getattr(p, "order", None), dict)
            and p.order.get("side") == "buy")
        banked = len(self.round_trips) + in_flight
        relax = 0
        if banked < ROUND_TRIP_TARGET:
            expected = ROUND_TRIP_TARGET * min(elapsed, PACE_DEADLINE) / PACE_DEADLINE
            if elapsed >= RELAX3_SLOT:
                relax = 3
            elif elapsed >= RELAX2_SLOT and banked < expected + 4:
                relax = 2
            elif elapsed >= RELAX1_SLOT and banked < expected:
                relax = 1
        if elapsed >= NO_NEW_SLOT and relax == 0:
            return []  # too late for a fresh full trade; probes only

        equity = self.equity(state)
        stake_scale = 1.0
        if equity < PROBE_ONLY_BELOW:
            stake_scale = 0.0  # probe size only
        elif equity < HALVE_BELOW:
            stake_scale = 0.5

        # Entry scans are throttled to every few slots (exits still run
        # every batch); a few slots of entry delay costs little and keeps
        # per-batch work bounded over a 54k-slot window.
        if slot - self.last_entry_scan < 4:
            return []
        self.last_entry_scan = slot
        while self.recent:
            oldest = next(iter(self.recent))
            if slot - self.recent[oldest] <= STALE_SLOTS:
                break
            del self.recent[oldest]

        scored = []
        for mint in list(self.recent):
            if mint in self.sent_buy or mint in state.positions:
                continue
            if mint in pending_mints:
                continue
            result = self.candidate_score(state, mint, slot, 0)
            if result is None and relax > 0:
                result = self.candidate_score(state, mint, slot, relax)
            if result is not None:
                scored.append((result[0], mint, result[1]))
        # Best score first; mint name breaks ties deterministically.
        scored.sort(key=lambda item: (-item[0], item[1]))

        try:
            free_cash = state.free_cash_lamports()
        except Exception:
            free_cash = state.cash
        try:
            tx_fee = state.tx_fee_lamports()
        except Exception:
            tx_fee = 105_000

        orders = []
        for score, mint, probe in scored:
            if len(orders) >= slots_free:
                break
            try:
                cap = state.max_buy_lamports(mint)
            except Exception:
                cap = 0
            if cap < MIN_STAKE:
                continue
            if probe or stake_scale == 0.0:
                stake = PROBE_STAKE
            else:
                strength = max(0.0, min(1.0, score / 2.2))
                stake = int((BASE_STAKE + (MAX_STAKE - BASE_STAKE) * strength)
                            * stake_scale)
            stake = min(stake, int(cap * 0.95))
            if stake < MIN_STAKE:
                continue
            if stake + tx_fee > free_cash - CASH_RESERVE:
                stake = free_cash - CASH_RESERVE - tx_fee
                if stake < MIN_STAKE:
                    break
            curve = state.curves.get(mint)
            price = self.price_of(curve) if curve is not None else None
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": int(stake),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.sent_buy.add(mint)
            ob = self.obs[mint]
            ob.stake = int(stake)
            ob.probe = probe or stake_scale == 0.0
            ob.entry_slot = slot
            ob.entry_price = price
            if price is not None:
                ob.peak_price = price
            free_cash -= stake + tx_fee
        return orders

    # -- main callback --------------------------------------------------
    def on_batch(self, state, batch):
        slot = getattr(state, "slot", None)
        if slot is None and isinstance(batch, dict):
            slot = batch.get("slot", 0)
        slot = int(slot or 0)
        if self.first_slot is None:
            self.first_slot = slot
            self.hello = getattr(state, "hello", None)
        elapsed = slot - self.first_slot

        # Fold this batch's events into observations; also refresh held
        # and pending mints so exits see fresh prices even in quiet slots.
        events = batch.get("events", []) if isinstance(batch, dict) else []
        seen = []
        for event in events or []:
            if isinstance(event, dict) and event.get("mint"):
                seen.append(event["mint"])
        for mint in seen:
            self.observe(state, mint, slot)
        for mint in list(state.positions):
            self.observe(state, mint, slot)

        # A position that vanished without our sell (curve completed and
        # the harness closed it) still counts as a round trip.
        for mint, cost in self.prev_held.items():
            if mint not in state.positions and cost >= 10_000_000:
                self.round_trips.add(mint)

        pending_mints = set()
        for pending in state.pending.values():
            order = getattr(pending, "order", None)
            if isinstance(order, dict) and order.get("mint"):
                pending_mints.add(order["mint"])

        orders = self.exit_orders(state, slot, elapsed, pending_mints)

        try:
            committed = state.committed_position_count()
        except Exception:
            committed = len(state.positions) + len(pending_mints)
        slots_free = MAX_POSITIONS - committed
        # Sells sent now do not free a slot until they fill (2-slot
        # latency), so entries only use genuinely free slots.
        orders.extend(self.entry_orders(state, slot, elapsed,
                                        pending_mints, slots_free))

        self.prev_held = {mint: holding.cost_lamports
                          for mint, holding in state.positions.items()}

        # Prune stale observations occasionally to bound memory.
        if slot - self.last_prune >= 2_000:
            self.last_prune = slot
            for mint in list(self.obs):
                ob = self.obs[mint]
                if (mint not in state.positions
                        and slot - ob.last_seen > 6_000):
                    del self.obs[mint]
        return orders[:MAX_ORDERS]


_BOT = Bot()


def on_batch(state, batch):
    """Entry point handed to the shim: one batch in, orders out."""
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
