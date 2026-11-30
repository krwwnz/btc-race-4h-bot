"""Drift Rider v6 ("DipGrid TWAP"): a long-only cbBTC bot for the 4-hour race.

What the dev window's own numbers say (measured on the kit data and on
real local grades of v1-v5):
- 1-minute bars are mostly noise (mean |1m return| ~2.4 bps, ~30% flat) and
  fast momentum bleeds out: the kit's EMA-cross baseline lost -9.1% and
  RSI-Bollinger -4.1% on the dev window, while buy-and-hold made +$6.39 on
  a +104 bps net drift.
- The durable edges are (a) the slow drift itself and (b) sharp 1-hour
  dips that revert: buying a -40 bps 60-bar dip and selling on a +20 bps
  60-bar recovery made money across a whole parameter region. Faster
  dip scales (10-30 bars) all lose: at that scale the market has momentum,
  not reversion, so there is no cheap second signal.
- The killer cost is PRICE IMPACT, and it is charged on the SUM of one
  reply's orders at one open: v4's real fills show 10 x $100 buys at one
  open walking the price up 28 bps ($59,333.91 -> $59,500.61), so a
  full-size single-reply round trip pays ~40 bps, not the 26 bps the
  brief quotes. A $100 slice at one open pays ~1.6 bps of impact instead.
  So this bot TWAPs in and out: one $100 slice per bar, ten bars to full
  size. Same 20 filled orders per round trip, far less impact.
  The TWAP alone lifted the grade from +$1.78 (v4) to +$8.32 (v5).
- The race guardrail needs >= 20 filled orders in 240 bars. One MR round
  trip is 20 orders, but the dev window's round trips cluster (its
  quietest 4-hour blocks hold 0-7 orders), so a 15 bps grid on $100
  slices, run only while the MR target is 0 and holding at most 3 slices,
  farms the extra orders. It costs some PnL (the 15 bps scale is where
  momentum starts to bite), which is why the grid is capped at 3 slices.

Final local grade (grade-local --driver process --worktree): net PnL
+$4.45, 142 trades, win rate 35%, max drawdown 1.34%, exposure 0.26,
fees $6.32, 0 rejected, guardrails met. The same-clock-hours 4-hour
block of the dev window (bars 0-240) holds 31 filled orders.

Rules, per batch (all deterministic, closes only, no clock, no env):
- 60-bar return R60 (needs 61 closes). Dip: R60 < -40 bps. Rip: R60 > +20.
- Target position: 10 slices on a dip, 0 slices on a rip or on a -60 bps
  stop from cost. Move one $100 slice per batch toward the target.
- While the MR target is 0, a 15 bps grid on $100 slices (at most 3):
  buy one slice on a 15 bps down-step from the last trade price, sell
  one on a 15 bps up-step. A dip overrides the grid and commits full
  size through the same one-slice-per-bar walk.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- tunable constants (v5) ---
WINDOW = 60             # bars for the dip/rip return
DIP_BPS = 40            # 60-bar return below -40 bps is a dip
RIP_BPS = 20            # 60-bar return above +20 bps is a rip
GRID_BPS = 15           # grid step, in bps from the last trade price
GRID_SLICES = 3         # most slices the grid ever holds while the MR is flat
MAX_SLICES = 10         # at most 10 slices of $100 = full size
SLICE_USDC = 100_000_000  # $100 per order: the min notional
SELL_SLICE_USDC = 110_000_000  # $110 sell slices: stays >= $100 after truncation
STOP_BPS = 60           # sell all when the position is -60 bps under cost
MAX_SLIPPAGE_BPS = 100  # 1% past the close an order was decided on


class Bot:
    def __init__(self):
        self.closes = []
        self.trades = 0       # filled orders seen so far
        self.last_px = None   # close at the last trade decision
        self.target = 0       # slices we are walking toward

    def _r60_bps(self):
        """60-bar return in bps, or None before 61 closes."""
        if len(self.closes) < WINDOW + 1:
            return None
        now = self.closes[-1]
        then = self.closes[-1 - WINDOW]
        return (now - then) * 10_000 // then

    def _qty_for_value(self, state, value_micro, price):
        """Base qty worth value_micro at price (integer truncation)."""
        sym = state.hello["symbols"][0]
        qty_scale = sym["qty_scale"]
        price_scale = sym["price_scale"]
        quote_scale = state.hello["capital"]["quote_scale"]
        return value_micro * 10 ** (qty_scale + price_scale) // (
            price * 10 ** quote_scale
        )

    def _buy_one(self):
        return [
            {
                "side": "buy",
                "symbol": SYMBOL,
                "notional_quote_units": SLICE_USDC,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        ]

    def _sell_one(self, state, held, close, slices):
        """Sell one slice ($110), or the whole remainder when it is the last."""
        if slices <= 1:
            return [
                {
                    "side": "sell",
                    "symbol": SYMBOL,
                    "qty": held.qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            ]
        qty = self._qty_for_value(state, SELL_SLICE_USDC, close)
        if 0 < qty < held.qty and state.value(SYMBOL, qty) >= SLICE_USDC:
            return [
                {
                    "side": "sell",
                    "symbol": SYMBOL,
                    "qty": qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            ]
        return [
            {
                "side": "sell",
                "symbol": SYMBOL,
                "qty": held.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        ]


def on_batch(state, batch):
    bot = state.bot
    for fill in batch.get("fills", []):
        if fill.get("status") == "filled":
            bot.trades += 1

    bar = None
    for b in batch.get("bars", []):
        if b.get("symbol") == SYMBOL:
            bar = b
            break
    if bar is None:
        return []
    close = int(bar["c"])
    bot.closes.append(close)
    if bot.last_px is None:
        bot.last_px = close
    if state.warming_up:
        return []

    r60 = bot._r60_bps()
    held = state.positions.get(SYMBOL)
    slices = 0
    value = 0
    if held is not None:
        value = state.value(SYMBOL, held.qty)
        slices = value // SLICE_USDC

    # --- set the target from the MR signal ---
    if r60 is not None:
        if r60 < -DIP_BPS:
            bot.target = MAX_SLICES
        elif r60 > RIP_BPS:
            bot.target = 0
    if held is not None and value * 10_000 <= held.cost * (10_000 - STOP_BPS):
        bot.target = 0

    # --- walk one slice toward the target ---
    if slices < bot.target:
        if (
            state.cash >= SLICE_USDC
            and state.weight_room(SYMBOL) >= SLICE_USDC
        ):
            bot.last_px = close
            return bot._buy_one()
        return []
    if slices > bot.target:
        bot.last_px = close
        return bot._sell_one(state, held, close, slices)

    # --- at target: grid only while the MR target is 0 (flat or a small
    # grid position). The grid moves the target by one slice; the walk above
    # executes it. It never holds more than GRID_SLICES slices. ---
    if bot.target < GRID_SLICES and slices == bot.target:
        if close * 10_000 <= bot.last_px * (10_000 - GRID_BPS):
            bot.target += 1
            if (
                state.cash >= SLICE_USDC
                and state.weight_room(SYMBOL) >= SLICE_USDC
            ):
                bot.last_px = close
                return bot._buy_one()
            bot.target -= 1
            return []
        if close * 10_000 >= bot.last_px * (10_000 + GRID_BPS):
            # up-step: re-anchor so the next down-step is measured from here
            bot.last_px = close
    elif bot.target > 0 and slices == bot.target:
        if close * 10_000 >= bot.last_px * (10_000 + GRID_BPS):
            bot.target -= 1
            bot.last_px = close
            return bot._sell_one(state, held, close, slices)
    return []


def on_hello(state):
    state.bot = Bot()


def on_done(state, done):
    bot = getattr(state, "bot", None)
    trades = bot.trades if bot is not None else -1
    print(
        "done: final equity %d micro-USDC, filled orders %d"
        % (state.equity, trades),
        file=sys.stderr,
    )


makefun_bars.run(on_batch, on_hello=on_hello, on_done=on_done)
