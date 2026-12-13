"""Selective momentum bot for the pump.fun paper replay (agent-fun/replay/v2).

Wire contract
-------------
The harness speaks newline-delimited JSON on stdin/stdout.  It first sends a
``hello`` line (protocol, seed, capital, caps, fees), then one ``batch`` line
per slot carrying that slot's chain ``events`` (CreateEvent / TradeEvent /
CompleteEvent), ``marks`` for held coins, ``fills`` of earlier orders and the
``account`` (cash + positions).  Every batch must be answered with exactly
one reply line echoing its ``seq`` and listing our ``orders`` for that slot
(possibly none).  A final ``done`` line needs no reply.  Amounts on the wire
are decimal strings of lamports / token base units.

Strategy
--------
Fees (~1.25% of notional per side plus a fixed tx fee) and the 1%-of-real-
reserve order cap punish churn, so this bot trades rarely and small:

* Entry only on confirmed momentum: a coin past its first minute whose last
  ~2 minutes show many distinct buyers, buy-dominated SOL flow, a rising
  price near its window high (but not already vertical), and no single
  wallet dominating the flow.  Ticket size scales with the reserve cap and
  never exceeds a small fraction of the 10 SOL paper bankroll.
* Winners may be pyramided once or twice while flow stays positive;
  losers are cut by a hard stop, a flow-reversal exit, or a time stop.
  Profits are partly banked on a ladder, the rest rides a trailing stop.
* Risk caps: at most 4 concurrent positions, a total exposure cap, an
  equity drawdown brake that shrinks then halts new entries, a per-coin
  cooldown and entry limit, and a full flatten near the end of the window.
* The guardrail needs round trips on at least 20 distinct mints, so entry
  thresholds relax in deterministic steps if the distinct-mint pace falls
  behind the six-hour clock, ending in minimum-size probes of liquid,
  still-buy-dominated coins.  Probes are kept tiny so qualifying never
  costs more than a few hundredths of a SOL in expectation.

Deterministic: decisions depend only on hello/batch contents and slot
numbers.  No clock, no randomness, no environment, no network.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
WINDOW_SLOTS = 54_000          # six hours at roughly 400 ms per slot
FEE_KEEP = 0.9875              # value kept after ~95 + ~30 bps curve fees
MIN_ROUND_TRIP = 10_000_000    # 0.01 SOL: guardrail minimum buy

# --- entry signal -----------------------------------------------------------
TAPE_SLOTS = 300               # momentum lookback (~2 minutes)
MIN_AGE_SLOTS = 150            # ignore the first ~minute of a coin's life
MIN_RESERVE_SOL = 3.0          # real SOL reserve proving real demand
MAX_RESERVE_SOL = 84.0         # stay off the very edge of completion
MIN_BUYS = 9
MIN_BUYERS = 7
MIN_BUY_SOL = 0.9
MIN_NET_SOL = 0.55
MIN_BUY_SHARE = 0.68
MAX_BUYER_SHARE = 0.45
MIN_PRICE_UP = 0.04
MAX_PRICE_UP = 0.65
NEAR_HIGH = 0.92

# --- sizing / risk ----------------------------------------------------------
BASE_TICKET_SOL = 0.055
MAX_TICKET_SOL = 0.085
MAX_POSITION_SOL = 0.16        # including pyramid adds
MAX_OPEN = 4
MAX_EXPOSURE_SOL = 0.55
BUY_SLIPPAGE_BPS = 600
SELL_SLIPPAGE_BPS = 10_000
MAX_ORDERS_PER_BATCH = 6

# --- exits ------------------------------------------------------------------
STOP_LOSS = 0.11               # sell all if value <= cost * (1 - this)
LADDER_UP = 0.32               # bank half once up this much
TRAIL_ARM = 0.18               # trailing stop arms at this gain
TRAIL_GAP = 0.11               # ... and sells this far below the peak value
TAKE_ALL_UP = 0.85             # sell everything at this gain, no questions
FLOW_EXIT_NET_SOL = -0.45      # net outflow over the short window ...
FLOW_EXIT_SLOTS = 200          # ... that ends a non-winning position
TIME_STOP_SLOTS = 4_500        # ~30 min without follow-through: leave
MAX_HOLD_SLOTS = 10_500        # ~70 min absolute cap
COOLDOWN_SLOTS = 1_800
MAX_ENTRIES_PER_MINT = 2
FLATTEN_TAIL_SLOTS = 700       # sell everything this close to the end
NO_NEW_AFTER = 0.93            # fraction of window after which only probes


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    """Latest curve state plus a short rolling tape for one mint."""

    __slots__ = (
        "mint", "created_slot", "complete", "v_quote", "v_token",
        "r_quote", "r_token", "tape", "prices", "entries",
        "cooldown_until", "last_trade_slot",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = None
        self.complete = False
        self.v_quote = 0
        self.v_token = 0
        self.r_quote = 0
        self.r_token = 0
        self.tape = deque(maxlen=512)    # (slot, is_buy, sol, user)
        self.prices = deque(maxlen=512)  # (slot, price)
        self.entries = 0
        self.cooldown_until = -1
        self.last_trade_slot = slot

    def price(self):
        if self.v_token > 0 and self.v_quote > 0:
            return self.v_quote / self.v_token
        return 0.0

    def reserve_sol(self):
        return self.r_quote / LAMPORTS

    def set_reserves(self, v_quote, v_token, r_quote, r_token):
        if v_quote:
            self.v_quote = v_quote
        if v_token:
            self.v_token = v_token
        self.r_quote = r_quote
        self.r_token = r_token


class Held:
    """Bookkeeping for one open position, beyond what the account reports."""

    __slots__ = ("since_slot", "peak_value", "adds", "banked")

    def __init__(self, slot):
        self.since_slot = slot
        self.peak_value = 0.0
        self.adds = 0
        self.banked = False


class Bot:
    def __init__(self, hello):
        self.hello = hello or {}
        caps = self.hello.get("caps") or {}
        self.max_open_cap = _int(caps.get("max_open_positions"), 5) or 5
        self.max_orders_cap = _int(caps.get("max_orders_per_batch"), 16) or 16
        self.order_bps = _int(caps.get("max_order_bps_of_real_reserve"), 100)
        fees = self.hello.get("fees") or {}
        self.tx_fee = (
            _int(fees.get("base_fee_lamports"), 5_000)
            + _int(fees.get("priority_fee_lamports"), 100_000)
        )
        capital = (self.hello.get("capital") or {}).get("lamports")
        self.cash = _int(capital, 10 * LAMPORTS)
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.coins = {}           # mint -> Coin, first-seen order
        self.held = {}            # mint -> Held
        self.pending = {}         # client_id -> order dict
        self.bought_mints = set()  # distinct mints with a filled >=0.01 buy
        self.first_slot = None
        self.slot = -1
        self.next_id = 1
        self.equity_peak = self.cash / LAMPORTS

    # -- state folding -------------------------------------------------------

    def _coin(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot)
            self.coins[mint] = coin
        return coin

    def _set_account(self, account):
        if not isinstance(account, dict):
            return
        self.cash = _int(account.get("cash_lamports"), self.cash)
        positions = {}
        for pos in account.get("positions") or []:
            tokens = _int(pos.get("token_amount"))
            if tokens > 0 and pos.get("mint"):
                positions[pos["mint"]] = (tokens, _int(pos.get("cost_lamports")))
        self.positions = positions
        for mint in positions:
            if mint not in self.held:
                self.held[mint] = Held(self.slot)
        for mint in list(self.held):
            if mint not in positions and not self._pending_for(mint, "buy"):
                del self.held[mint]

    def _pending_for(self, mint, side=None):
        for order in self.pending.values():
            if order["mint"] == mint and (side is None or order["side"] == side):
                return True
        return False

    def apply_batch(self, batch):
        self.slot = _int(batch.get("slot"), self.slot)
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in batch.get("fills") or []:
            order = self.pending.pop(fill.get("client_id"), None)
            if (
                fill.get("status") == "filled"
                and fill.get("side") == "buy"
                and _int(fill.get("quote_lamports")) >= MIN_ROUND_TRIP
                and fill.get("mint")
            ):
                self.bought_mints.add(fill["mint"])
            elif order is not None and fill.get("status") != "filled":
                coin = self.coins.get(order["mint"])
                if coin is not None and order["side"] == "buy":
                    coin.entries = max(0, coin.entries - 1)
        self._set_account(batch.get("account"))
        for mark in batch.get("marks") or []:
            mint = mark.get("mint")
            if not mint:
                continue
            coin = self._coin(mint, self.slot)
            coin.set_reserves(
                _int(mark.get("virtual_quote_reserves")),
                _int(mark.get("virtual_token_reserves")),
                _int(mark.get("real_quote_reserves")),
                _int(mark.get("real_token_reserves")),
            )
        traded = []
        for event in batch.get("events") or []:
            kind = event.get("event")
            mint = event.get("mint")
            if not mint:
                continue
            slot = _int(event.get("slot"), self.slot)
            coin = self._coin(mint, slot)
            if kind == "CreateEvent":
                coin.created_slot = slot
                coin.set_reserves(
                    _int(event.get("virtual_quote_reserves")),
                    _int(event.get("virtual_token_reserves")),
                    0,
                    _int(event.get("real_token_reserves")),
                )
            elif kind == "TradeEvent":
                coin.set_reserves(
                    _int(event.get("virtual_quote_reserves")),
                    _int(event.get("virtual_token_reserves")),
                    _int(event.get("real_quote_reserves")),
                    _int(event.get("real_token_reserves")),
                )
                sol = _int(event.get("quote_amount") or event.get("sol_amount")) / LAMPORTS
                coin.tape.append((slot, bool(event.get("is_buy")), sol, event.get("user") or ""))
                price = coin.price()
                if price > 0:
                    coin.prices.append((slot, price))
                coin.last_trade_slot = slot
                traded.append(mint)
            elif kind == "CompleteEvent":
                coin.complete = True
        return traded

    # -- helpers -------------------------------------------------------------

    def elapsed(self):
        if self.first_slot is None:
            return 0
        return max(0, self.slot - self.first_slot)

    def max_buy(self, coin):
        if coin.complete or coin.r_quote <= 0:
            return 0
        return coin.r_quote * self.order_bps // 10_000

    def position_value_sol(self, mint):
        """Estimated sell proceeds (SOL) for the whole position, after fees."""
        pos = self.positions.get(mint)
        coin = self.coins.get(mint)
        if not pos or coin is None or coin.v_token <= 0:
            return 0.0
        tokens = pos[0]
        gross = tokens * coin.v_quote / (coin.v_token + tokens) / LAMPORTS
        return gross * FEE_KEEP - self.tx_fee / LAMPORTS

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= _int(order.get("quote_lamports"))
        return free

    def committed_count(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def exposure_sol(self):
        total = 0.0
        for mint, (_, cost) in self.positions.items():
            total += cost / LAMPORTS
        for order in self.pending.values():
            if order["side"] == "buy":
                total += _int(order.get("quote_lamports")) / LAMPORTS
        return total

    def flow(self, coin, slots):
        """(buys, distinct buyers, buy_sol, sell_sol, top buyer share)."""
        since = self.slot - slots
        buys = 0
        buy_sol = 0.0
        sell_sol = 0.0
        by_user = {}
        for slot, is_buy, sol, user in coin.tape:
            if slot < since:
                continue
            if is_buy:
                buys += 1
                buy_sol += sol
                by_user[user] = by_user.get(user, 0.0) + sol
            else:
                sell_sol += sol
        top = max(by_user.values()) / buy_sol if buy_sol > 0 and by_user else 1.0
        return buys, len(by_user), buy_sol, sell_sol, top

    def price_move(self, coin, slots):
        """(return over window, price / window high) or (0, 0) if unknown."""
        since = self.slot - slots
        start = None
        high = 0.0
        last = 0.0
        for slot, price in coin.prices:
            if slot < since:
                start = price
                continue
            if start is None:
                start = price
            high = max(high, price)
            last = price
        if not start or not high or not last:
            return 0.0, 0.0
        return last / start - 1.0, last / high

    def distinct_pace(self):
        """How far behind the 20-mint guardrail pace we are (0 = on pace)."""
        done = len(self.bought_mints)
        for order in self.pending.values():
            if order["side"] == "buy" and _int(order.get("quote_lamports")) >= MIN_ROUND_TRIP:
                done += 0 if order["mint"] in self.bought_mints else 1
        frac = min(1.0, self.elapsed() / WINDOW_SLOTS)
        # Aim to clear 24 distinct mints by 80% of the window.
        target = 24.0 * min(1.0, frac / 0.8)
        return target - done, done

    # -- decisions -----------------------------------------------------------

    def decide(self, traded):
        orders = []
        budget = min(MAX_ORDERS_PER_BATCH, self.max_orders_cap)
        tail = WINDOW_SLOTS - self.elapsed() <= FLATTEN_TAIL_SLOTS

        # 1) Exits first: they free position slots and bank profit.
        for mint in list(self.positions):
            if len(orders) >= budget:
                break
            if self._pending_for(mint, "sell"):
                continue
            coin = self.coins.get(mint)
            if coin is not None and coin.complete:
                continue  # the replay closes completed curves itself
            tokens, cost = self.positions[mint]
            held = self.held.setdefault(mint, Held(self.slot))
            value = self.position_value_sol(mint)
            held.peak_value = max(held.peak_value, value)
            cost_sol = cost / LAMPORTS
            gain = value / cost_sol - 1.0 if cost_sol > 0 else 0.0
            age = self.slot - held.since_slot
            sell_tokens = 0
            if tail or age >= MAX_HOLD_SLOTS:
                sell_tokens = tokens
            elif gain <= -STOP_LOSS or gain >= TAKE_ALL_UP:
                sell_tokens = tokens
            elif gain >= LADDER_UP and not held.banked:
                sell_tokens = max(1, tokens // 2)
                held.banked = True
            elif (
                held.peak_value >= cost_sol * (1.0 + TRAIL_ARM)
                and value <= held.peak_value * (1.0 - TRAIL_GAP)
            ):
                sell_tokens = tokens
            elif age >= TIME_STOP_SLOTS and gain < 0.05:
                sell_tokens = tokens
            elif coin is not None and gain < 0.02 and age > 300:
                _, _, buy_sol, sell_sol, _ = self.flow(coin, FLOW_EXIT_SLOTS)
                if buy_sol - sell_sol <= FLOW_EXIT_NET_SOL:
                    sell_tokens = tokens
            if sell_tokens > 0:
                orders.append(self._order("sell", mint, sell_tokens))
                if sell_tokens >= tokens and coin is not None:
                    coin.cooldown_until = self.slot + COOLDOWN_SLOTS

        if tail:
            return orders

        # Drawdown brake on approximate equity.
        equity = self.cash / LAMPORTS + sum(
            self.position_value_sol(m) for m in self.positions
        )
        self.equity_peak = max(self.equity_peak, equity)
        drawdown = 1.0 - equity / self.equity_peak if self.equity_peak > 0 else 0.0
        behind, done = self.distinct_pace()
        frac = self.elapsed() / WINDOW_SLOTS

        # 2) Pyramid adds into positions that are working.
        for mint in list(self.positions):
            if len(orders) >= budget:
                break
            coin = self.coins.get(mint)
            held = self.held.get(mint)
            if coin is None or held is None or coin.complete or held.banked:
                continue
            if held.adds >= 2 or self._pending_for(mint):
                continue
            tokens, cost = self.positions[mint]
            cost_sol = cost / LAMPORTS
            if cost_sol >= MAX_POSITION_SOL:
                continue
            value = self.position_value_sol(mint)
            if cost_sol <= 0 or value < cost_sol * 1.07:
                continue
            buys, buyers, buy_sol, sell_sol, _ = self.flow(coin, TAPE_SLOTS)
            if buys < 6 or buy_sol - sell_sol < 0.3:
                continue
            amount = self._ticket(coin, scale=0.7, drawdown=drawdown)
            amount = min(amount, int((MAX_POSITION_SOL - cost_sol) * LAMPORTS))
            if amount >= MIN_ROUND_TRIP and self._affordable(amount):
                orders.append(self._order("buy", mint, amount))
                held.adds += 1

        # 3) Fresh entries among coins that traded this slot, best flow first.
        if drawdown > 0.15 and behind <= 0:
            return orders
        candidates = []
        seen = set()
        for mint in traded:
            if mint in seen or mint in self.positions or self._pending_for(mint):
                continue
            seen.add(mint)
            coin = self.coins.get(mint)
            if coin is None or coin.complete:
                continue
            score = self._entry_score(coin, behind, frac)
            if score is not None:
                candidates.append((score, mint))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        for score, mint in candidates:
            if len(orders) >= budget:
                break
            if self.committed_count() + self._new_buys(orders) >= min(MAX_OPEN, self.max_open_cap):
                break
            if self.exposure_sol() + self._orders_sol(orders) >= MAX_EXPOSURE_SOL:
                break
            coin = self.coins[mint]
            probe = score < 0  # guardrail probe: minimum sensible size
            scale = 0.35 if probe else 1.0
            amount = self._ticket(coin, scale=scale, drawdown=drawdown)
            if probe:
                amount = min(amount, 22_000_000)  # at most 0.022 SOL
            if amount < MIN_ROUND_TRIP or not self._affordable(amount):
                continue
            orders.append(self._order("buy", mint, amount))
            coin.entries += 1
        return orders

    def _new_buys(self, orders):
        held = set(self.positions)
        return len({o["mint"] for o in orders if o["side"] == "buy" and o["mint"] not in held})

    def _orders_sol(self, orders):
        return sum(_int(o.get("quote_lamports")) for o in orders if o["side"] == "buy") / LAMPORTS

    def _affordable(self, amount):
        # Keep a fat cash buffer: this strategy never needs the bankroll.
        return self.free_cash() - amount - self.tx_fee >= 2 * LAMPORTS

    def _ticket(self, coin, scale, drawdown):
        cap = self.max_buy(coin)
        want = int(BASE_TICKET_SOL * scale * LAMPORTS)
        if drawdown > 0.08:
            want //= 2
        # Never spend more than 80% of the size cap: less price impact,
        # and headroom if reserves move during the 2-slot latency.
        amount = min(want, int(MAX_TICKET_SOL * LAMPORTS), cap * 4 // 5)
        return amount

    def _entry_score(self, coin, behind, frac):
        """Positive score for a momentum entry, -1 for a guardrail probe,
        None for no trade.  Thresholds relax only when the distinct-mint
        pace is behind, and probes only late or well behind."""
        if coin.entries >= MAX_ENTRIES_PER_MINT or self.slot < coin.cooldown_until:
            return None
        reserve = coin.reserve_sol()
        if reserve < MIN_RESERVE_SOL or reserve > MAX_RESERVE_SOL:
            return None
        if coin.created_slot is not None and self.slot - coin.created_slot < MIN_AGE_SLOTS:
            return None
        if self.max_buy(coin) < 15_000_000:  # cap must allow a real ticket
            return None
        buys, buyers, buy_sol, sell_sol, top_share = self.flow(coin, TAPE_SLOTS)
        net = buy_sol - sell_sol
        total = buy_sol + sell_sol
        share = buy_sol / total if total > 0 else 0.0
        up, near_high = self.price_move(coin, TAPE_SLOTS)

        # Relaxation tiers driven purely by guardrail pace.
        if behind > 6:
            tier = 2
        elif behind > 2:
            tier = 1
        else:
            tier = 0
        min_buys = MIN_BUYS - 2 * tier
        min_buyers = MIN_BUYERS - 2 * tier
        min_net = MIN_NET_SOL * (1.0 - 0.3 * tier)
        min_share = MIN_BUY_SHARE - 0.05 * tier

        strong = (
            buys >= min_buys
            and buyers >= min_buyers
            and buy_sol >= MIN_BUY_SOL * (1.0 - 0.25 * tier)
            and net >= min_net
            and share >= min_share
            and top_share <= MAX_BUYER_SHARE + 0.07 * tier
            and MIN_PRICE_UP - 0.015 * tier <= up <= MAX_PRICE_UP
            and near_high >= NEAR_HIGH - 0.03 * tier
        )
        if strong and frac <= NO_NEW_AFTER:
            # Rank by net inflow, breadth and reserve depth.
            return net + 0.15 * buyers + 0.02 * reserve
        # Guardrail probe: liquid, still net-bought, not collapsing.
        if (
            (behind > 4 or (frac > 0.7 and behind > 0))
            and reserve >= 4.0
            and buys >= 5
            and buyers >= 4
            and net > 0.15
            and share >= 0.55
            and up > -0.08
        ):
            return -1.0
        return None

    def _order(self, side, mint, amount):
        client_id = "o%d" % self.next_id
        self.next_id += 1
        if side == "buy":
            order = {
                "side": "buy",
                "client_id": client_id,
                "mint": mint,
                "quote_lamports": str(int(amount)),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        else:
            order = {
                "side": "sell",
                "client_id": client_id,
                "mint": mint,
                "token_amount": str(int(amount)),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            }
        self.pending[client_id] = order
        return order

    def on_batch(self, batch):
        traded = self.apply_batch(batch)
        try:
            return self.decide(traded)
        except Exception:
            # A missed slot is cheap; a crashed run scores nothing.
            return []


def run(source=None, sink=None):
    source = source if source is not None else sys.stdin
    sink = sink if sink is not None else sys.stdout
    bot = None
    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            if bot is None:
                bot = Bot({})
            orders = bot.on_batch(message)
            reply = {"type": "reply", "seq": message.get("seq"), "orders": orders}
            sink.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sink.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    run()
