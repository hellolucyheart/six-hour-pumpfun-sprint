"""Lucy Sniper Mk II — a paper-trading bot for the six-hour pump.fun replay
(agent-fun/replay/v2).

The bot speaks the replay protocol over stdin/stdout: the harness sends a
``hello`` line with the capital, caps, latency and fees, then one ``batch``
per slot window carrying the events, marks and fills for that slot, and the
bot answers every batch with one reply echoing its ``seq`` and the ``orders``
it wants placed. A final ``done`` line closes the run. Every number the
harness sends is a u64 decimal string; the bot keeps all of its own books
in lamports (ints) and prices as plain float ratios, so two runs of the
same replay produce the same action log byte for byte: no clock, no
randomness, and iteration only over insertion-ordered dicts and the batch's
own lists.

Strategy, in one paragraph: snipe fresh launches that already show real
buying, take profit in two steps, cut losers fast. Every coin is watched
from its CreateEvent. In its first few slots the bot reads the opening
tape: how big the creator's own buy was, how many distinct wallets piled
in with it (a launch bundled by many wallets in its first slot is usually
the creator's cluster waiting to dump), whether the creator has already
sold, how much real SOL the curve holds, and — the momentum gate — whether
the price has already ticked up with net buying behind it instead of
drifting down. It buys only launches that pass that filter, one stake per
coin, then exits on the first of a two-step take-profit (half at +15%,
the rest at +35% or on a trailing stop), a stop loss, a short time limit,
or the creator selling while it holds. A pacing probe keeps the run above
the guardrail pace (at least 20 coins, each with a round trip of 0.01 SOL
or more) by opening tiny round trips on liquid curves whenever the bot's
own fills or coins lag the pace.

Paper money only: nothing here touches a real wallet, a real trade, or the
network. The grader runs it as ``python3 -P -s /bot/main.py`` with
``PYTHONHASHSEED=0``.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- Launch filter: what a coin's opening tape must show ------------------
MAX_AGE_SLOTS = 3          # oldest age (slots since create) a first buy may be decided at
MIN_REAL_SOL = 0.5         # curve real SOL bounds at decision time
MAX_REAL_SOL = 30.0
MAX_DEV_BUY_SOL = 2.5      # creator's own buys in the create slot, at most
MIN_TRADES = 3             # trades seen before entry: the tape must have some history
MIN_BUYERS = 2             # distinct non-creator buyers seen before entry, at least
MAX_BUYERS = 3             # distinct non-creator buyers seen before entry, at most
MIN_RUNUP = 1.03           # price now over the create price: must already be rising
MAX_RUNUP = 1.45           # ... but not already vertical (late to a vertical move = exit liquidity)
SKIP_DEV_SOLD = True       # creator sold before entry: skip the coin

# --- Sizing ----------------------------------------------------------------
STAKE_SOL = 0.12           # lamports to aim for per coin in total
MIN_BUY_SOL = 0.05         # smallest single buy worth paying the tx fee for
MAX_POSITIONS = 5          # most positions open at once (the caps allow 5)
BUY_SLIPPAGE_BPS = 10000
SELL_SLIPPAGE_BPS = 10000

# --- Exits -----------------------------------------------------------------
TP1 = 0.15                 # sell half the position at +15%
TP1_PART = 0.5             # fraction of tokens sold at TP1
TP2 = 0.35                 # sell the rest at +35%
STOP_LOSS = 0.08           # sell all when value falls to cost * (1 - STOP_LOSS)
STOP_AFTER_TP1 = 0.02       # after TP1, the rest stops out at cost * (1 - STOP_AFTER_TP1)
TRAIL_ARM = 0.08           # trailing stop arms once peak value reaches cost * (1 + TRAIL_ARM)
TRAIL = 0.08               # sell all when value falls to peak * (1 - TRAIL)
MAX_HOLD_SLOTS = 8         # exit after this many slots held
STALE_SLOTS = 120          # exit when no trade has hit the coin for this many slots
EXIT_ON_DEV_SELL = True    # exit at once when the creator sells while held

# --- Guardrail pacing ------------------------------------------------------
TARGET_COINS = 24          # coins the run should reach (guardrail needs 20; +4 margin
                           # so the final 6 h window clears it even if a few probes fail)
TARGET_FILLS = 48          # fills the run should reach (the harness sets no fill floor)
PACE_SECONDS = 21600       # block-time seconds the pace is measured over (6 h final window)
PROBE_SOL = 0.012          # probe buy size (above the 0.01 SOL round-trip floor)
MAX_PROBES = 1             # most probe round trips open at once

CURVE_FEE = 0.0125         # protocol 95 bps + creator 30 bps, charged on every fill


def _lamports(sol):
    return int(sol * LAMPORTS_PER_SOL)


class Coin:
    """One watched launch, from its CreateEvent on."""

    __slots__ = ("created", "creator", "vq0", "vt0", "dev_buy", "trades",
                 "buyers", "bought", "sold_by_others", "dev_sold",
                 "last_trade_slot", "done", "complete", "buys_sent")

    def __init__(self, created, creator, vq0, vt0):
        self.created = created
        self.creator = creator
        self.vq0 = vq0             # create-time reserves: the run-up is measured against them
        self.vt0 = vt0
        self.dev_buy = 0           # creator's own buys in the create slot (lamports)
        self.trades = 0
        self.buyers = set()        # non-creator buyers (membership only)
        self.bought = 0            # lamports bought by anyone
        self.sold_by_others = 0    # lamports sold by non-creators
        self.dev_sold = False
        self.last_trade_slot = created
        self.done = False          # never buy it again (exited, filtered out, completed)
        self.complete = False
        self.buys_sent = 0


class Position:
    """Bookkeeping for one open sniper position."""

    __slots__ = ("opened", "peak", "tx_paid", "dev_sold_at_open", "tp1_done",
                 "basis")

    def __init__(self, opened, dev_sold_at_open):
        self.opened = opened
        self.peak = 0              # best close value seen (lamports)
        self.tx_paid = 0           # tx fees paid on this position's fills (lamports)
        self.dev_sold_at_open = dev_sold_at_open
        self.tp1_done = False      # the first (half) take-profit already taken
        self.basis = 0             # cost basis of the tokens still held (lamports)


class LucySniper:
    def __init__(self):
        self.coins = {}           # mint -> Coin, first-seen order
        self.held = {}            # mint -> Position, first-opened order
        self.probes = {}          # mint -> True once its probe sell is out
        self.my_fills = 0         # the bot's own filled orders (harness closes excluded)
        self.my_coins = set()     # mints the bot's own fills touched (membership only)
        self.first_time = None
        self.last_time = None

    def _sell_value(self, tokens, vq, vt):
        """What selling `tokens` against (vq, vt) pays after the 1.25% curve fee."""
        if tokens <= 0 or vt <= 0:
            return 0
        quote = tokens * vq // (vt + tokens)
        return quote - (quote * 125 + 9999) // 10000

    def _exit_decision(self, position, tokens, value, basis):
        """Decide how many tokens to sell now, and whether the position closes.

        The price ladder is checked in order: the first take-profit (half
        at +15%), the second take-profit (the rest at +35%), the stop loss
        (-8%), the stop-out after TP1 (-2% of cost), then the trailing stop
        (8% below the peak once the peak is 8% above cost). A zero or
        negative basis means there is no cost to judge the value against,
        so nothing is sold. Taking TP1 arms ``position.tp1_done`` when a
        partial amount is sold, so the stop-after-TP1 rule can see it.

        Returns ``(sell_tokens, exit_now)``; ``exit_now`` is True when the
        whole position leaves in this sale.
        """
        sell_tokens = 0
        exit_now = False
        if basis <= 0:
            return sell_tokens, exit_now
        if not position.tp1_done and value >= int(basis * (1.0 + TP1)):
            # First take-profit: sell half, keep the rest riding.
            sell_tokens = tokens // 2
            if sell_tokens <= 0:
                sell_tokens = tokens
                exit_now = True
            else:
                position.tp1_done = True
        elif value >= int(basis * (1.0 + TP2)):
            sell_tokens = tokens
            exit_now = True
        elif value <= int(basis * (1.0 - STOP_LOSS)):
            sell_tokens = tokens
            exit_now = True
        elif (position.tp1_done
                and value <= int(basis * (1.0 - STOP_AFTER_TP1))):
            sell_tokens = tokens
            exit_now = True
        elif (position.peak >= int(basis * (1.0 + TRAIL_ARM))
                and value <= int(position.peak * (1.0 - TRAIL))):
            sell_tokens = tokens
            exit_now = True
        return sell_tokens, exit_now

    def _passes_filter(self, state, coin, curve):
        """The rug + momentum filter: True when this fresh launch is worth one stake."""
        real_sol = curve.real_quote_reserves / LAMPORTS_PER_SOL
        if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
            return False
        if coin.dev_buy > _lamports(MAX_DEV_BUY_SOL):
            return False
        if coin.trades < MIN_TRADES:
            return False
        if len(coin.buyers) < MIN_BUYERS or len(coin.buyers) > MAX_BUYERS:
            return False
        if SKIP_DEV_SOLD and coin.dev_sold:
            return False
        # Net flow must be buying, not selling, into the entry.
        if coin.bought <= coin.sold_by_others:
            return False
        if coin.vq0 > 0 and coin.vt0 > 0:
            runup = (curve.virtual_quote_reserves * coin.vt0
                     / (curve.virtual_token_reserves * coin.vq0))
            if runup < MIN_RUNUP or runup > MAX_RUNUP:
                return False
        return True

    def on_batch(self, state, batch):
        now = batch["slot"]
        for event in batch["events"]:
            block_time = event.get("block_time")
            if block_time is not None:
                if self.first_time is None:
                    self.first_time = block_time
                if self.last_time is None or block_time > self.last_time:
                    self.last_time = block_time
            kind = event["event"]
            if kind == "CreateEvent":
                self.coins[event["mint"]] = Coin(
                    event["slot"], event["creator"],
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]))
            elif kind == "TradeEvent":
                coin = self.coins.get(event["mint"])
                if coin is None:
                    continue
                sol = int(event["sol_amount"])
                coin.trades += 1
                coin.last_trade_slot = event["slot"]
                is_dev = event["user"] == coin.creator
                if event["is_buy"]:
                    coin.bought += sol
                    if is_dev and event["slot"] == coin.created:
                        coin.dev_buy += sol
                    elif not is_dev:
                        coin.buyers.add(event["user"])
                elif is_dev:
                    coin.dev_sold = True
                else:
                    coin.sold_by_others += sol
            else:  # CompleteEvent
                coin = self.coins.get(event["mint"])
                if coin is not None:
                    coin.complete = True
                    coin.done = True

        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        orders = []
        pending_by_mint = {}
        for pending in state.pending.values():
            pending_by_mint[pending.order["mint"]] = True

        # --- fills: count the bot's own, track tx fees per position --------
        for fill in batch["fills"]:
            if fill["client_id"].startswith("_"):
                self.held.pop(fill["mint"], None)
                continue
            if fill["status"] == "filled":
                self.my_fills += 1
                self.my_coins.add(fill["mint"])
                position = self.held.get(fill["mint"])
                if position is not None:
                    position.tx_paid += int(fill["tx_fee_lamports"])
                elif fill["side"] == "buy":
                    coin = self.coins.get(fill["mint"])
                    position = Position(
                        fill["slot"], coin.dev_sold if coin is not None else False)
                    held_now = state.positions.get(fill["mint"])
                    if held_now is not None:
                        # Cost basis of the full position as the harness books it.
                        position.basis = int(held_now.cost_lamports)
                    self.held[fill["mint"]] = position

        # --- exits first ----------------------------------------------------
        selling = set()
        for mint in list(self.held):
            position = self.held[mint]
            held_now = state.positions.get(mint)
            if held_now is None:
                if mint not in pending_by_mint:
                    self.held.pop(mint)
                    coin = self.coins.get(mint)
                    if coin is not None:
                        coin.done = True
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tokens = int(held_now.token_amount)
            value = self._sell_value(tokens, curve.virtual_quote_reserves,
                                     curve.virtual_token_reserves) - tx
            # Own cost basis (scaled down after a partial take-profit), not the
            # harness's full-position figure: after selling half, value is the
            # remaining half's value and must be judged against half the cost.
            basis = position.basis + position.tx_paid
            if value > position.peak:
                position.peak = value
            # The whole price ladder (TP1/TP2/stop/trailing) lives in one
            # helper so the exit rules read as a single decision, not a
            # chain scattered through the batch loop.
            sell_tokens, exit_now = self._exit_decision(
                position, tokens, value, basis)
            if not exit_now and now - position.opened >= MAX_HOLD_SLOTS:
                sell_tokens = tokens
                exit_now = True
            coin = self.coins.get(mint)
            if coin is not None:
                if (EXIT_ON_DEV_SELL and coin.dev_sold
                        and not position.dev_sold_at_open):
                    sell_tokens = tokens
                    exit_now = True
                if now - coin.last_trade_slot >= STALE_SLOTS:
                    sell_tokens = tokens
                    exit_now = True
            if sell_tokens <= 0:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": sell_tokens,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            selling.add(mint)
            if exit_now:
                if coin is not None:
                    coin.done = True
                self.held.pop(mint, None)
            else:
                # Partial sale: scale the remaining basis, peak and paid fees
                # to the fraction of tokens still held.
                keep = tokens - sell_tokens
                position.basis = position.basis * keep // tokens
                position.tx_paid = position.tx_paid * keep // tokens
                position.peak = position.peak * keep // tokens

        # --- probe round trips: sell the probe as soon as its buy has landed --
        for mint in list(self.probes):
            held_now = state.positions.get(mint)
            curve = state.curves.get(mint)
            if held_now is None:
                if mint not in pending_by_mint:
                    self.probes.pop(mint)
                continue
            if curve is None or curve.complete or mint in pending_by_mint:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": int(held_now.token_amount),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            self.probes[mint] = True

        # --- entries: one stake per launch that passes the filter ------------
        free = state.free_cash_lamports()
        open_count = state.committed_position_count()
        for mint, coin in self.coins.items():
            if len(orders) >= cap:
                break
            if coin.done or coin.complete or coin.buys_sent > 0:
                continue
            age = now - coin.created
            if age > MAX_AGE_SLOTS:
                coin.done = True
                continue
            if open_count >= MAX_POSITIONS:
                continue
            if mint in pending_by_mint or mint in self.probes:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if not self._passes_filter(state, coin, curve):
                continue
            # Size at 90% of the size cap: reserves can shrink in the
            # 2-slot latency between deciding and filling, and an order
            # over the cap at fill time is rejected (and still pays tx).
            amount = min(_lamports(STAKE_SOL),
                         state.max_buy_lamports(mint) * 9 // 10)
            if amount < _lamports(MIN_BUY_SOL):
                continue
            if free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            coin.buys_sent += 1
            open_count += 1

        # --- guardrail pacing: open a probe when fills or coins lag ----------
        if (len(self.probes) < MAX_PROBES
                and self.first_time is not None and self.last_time is not None):
            # Back-loaded pace: launches arrive in bursts, so a linear
            # target over-fires probes early. Squaring the pace keeps the
            # target low while snipers accumulate and only calls for
            # probes late if the guardrail is genuinely at risk.
            pace = min(1.0, (self.last_time - self.first_time) / PACE_SECONDS)
            pace = pace * pace
            need_coins = len(self.my_coins) < int(TARGET_COINS * pace + 0.999999)
            need_fills = self.my_fills < int(TARGET_FILLS * pace + 0.999999)
            if need_coins or need_fills:
                min_real = (PROBE_SOL * makefun_bot.BPS
                            / state.hello["caps"]["max_order_bps_of_real_reserve"])
                traded = []
                seen = set()
                for event in batch["events"]:
                    if event["event"] == "TradeEvent" and event["mint"] not in seen:
                        seen.add(event["mint"])
                        traded.append(event["mint"])
                for mint in traded:
                    if len(orders) >= cap or len(self.probes) >= MAX_PROBES:
                        break
                    if (mint in self.held or mint in self.probes
                            or mint in pending_by_mint
                            or mint in state.positions):
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / LAMPORTS_PER_SOL < min_real * 1.5:
                        continue
                    if free < _lamports(PROBE_SOL) + 2 * tx:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": _lamports(PROBE_SOL),
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    self.probes[mint] = False
                    free -= _lamports(PROBE_SOL) + tx
        return orders


if __name__ == "__main__":
    makefun_bot.run(LucySniper().on_batch)
