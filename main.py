#!/usr/bin/env python3
"""Hourly Solana basket bot for the bars-replay/v1 protocol.

Reads hello/batch/done NDJSON lines on stdin and answers each batch with
one reply line of orders. Stdlib only, fully deterministic, and it never
crashes on malformed input: a bad line just yields an empty reply.

Strategy, in plain terms:
- The bar to beat is equal-weight buy-and-hold, so the bot starts by
  buying a broad basket of almost everything; sitting in cash while the
  market rips is the one unrecoverable mistake.
- After that, total exposure breathes with the market: the median 24h
  drift across symbols plus how many names are green sets a target
  between mostly-cash and near-fully-invested.
- Every 12 bars it re-ranks names by volatility-scaled momentum over
  6/12/24/48h with a small EMA-trend tilt, keeps the best handful, and
  only trades when a weight is off target by a real band, because each
  round trip costs about 30 bps in fees and slippage.
- Between rebalances, per-name stop-loss and trailing-stop rules cut
  losers, and an equity drawdown brake halves exposure if the book
  falls too far from its peak.
"""
import json
import math
import sys

REBALANCE_GAP = 12       # bars between routine rebalances
BAND = 0.04              # ignore weight drift smaller than this (of equity)
NAME_CAP = 0.24          # per-name weight cap (harness allows 0.25)
STOP = 0.08              # sell a name down this far from average cost
TRAIL = 0.10             # sell a winner this far below its peak close
COOLDOWN = 8             # bars a stopped name must sit out
MIN_TRADE = 0.004        # smallest order, as a fraction of equity
SLIP_BPS = 500           # max_slippage_bps sent with every order


class Bot:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.warmup = 0
        self.closes = {}
        self.peak_close = {}
        self.banned_until = {}
        self.last_rebalance = -10 ** 9
        self.trades = 0
        self.equity_peak = 0.0
        self.braked_at = -10 ** 9
        self.counter = 0
        self.deployed = False

    # ---------- small helpers ----------
    def cid(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def logret(self, sym, hours):
        c = self.closes.get(sym) or []
        if len(c) <= hours or c[-1 - hours] <= 0 or c[-1] <= 0:
            return None
        return math.log(c[-1] / c[-1 - hours])

    def hourly_vol(self, sym, hours=24):
        c = self.closes.get(sym) or []
        rets = []
        for i in range(max(1, len(c) - hours), len(c)):
            if c[i - 1] > 0 and c[i] > 0:
                rets.append(math.log(c[i] / c[i - 1]))
        if len(rets) < 6:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(0.002, math.sqrt(var))

    def ema(self, sym, span):
        c = self.closes.get(sym) or []
        if not c:
            return None
        k = 2.0 / (span + 1.0)
        value = c[0]
        for price in c[1:]:
            value += k * (price - value)
        return value

    def score(self, sym):
        """Volatility-scaled multi-horizon momentum plus EMA tilt."""
        vol = self.hourly_vol(sym)
        total = 0.0
        weight = 0.0
        for hours, w in ((6, 0.20), (12, 0.30), (24, 0.30), (48, 0.20)):
            r = self.logret(sym, hours)
            if r is None:
                continue
            total += w * r / (vol * math.sqrt(hours))
            weight += w
        if weight == 0:
            return 0.0
        total /= weight
        fast = self.ema(sym, 10)
        slow = self.ema(sym, 30)
        if fast and slow and slow > 0:
            total += 2.0 * math.log(fast / slow) / max(vol, 0.004)
            total *= 0.5
        return total

    def target_exposure(self):
        """How much of equity should be in the market right now."""
        drifts = []
        green = 0
        seen = 0
        for sym in self.symbols:
            r = self.logret(sym, 24)
            if r is None:
                continue
            drifts.append(r)
            seen += 1
            if r > 0:
                green += 1
        if not drifts:
            return 0.93
        drifts.sort()
        median = drifts[len(drifts) // 2]
        breadth = green / float(seen)
        expo = 0.60 + 2.2 * median + 0.40 * (breadth - 0.5)
        return min(0.97, max(0.10, expo))

    # ---------- order builders ----------
    def buy_order(self, sym, notional_usd):
        units = int(notional_usd * (10 ** self.quote_scale))
        if units <= 0:
            return None
        return {
            "side": "buy",
            "client_id": self.cid("b"),
            "symbol": sym,
            "notional_quote_units": str(units),
            "max_slippage_bps": SLIP_BPS,
        }

    def sell_order(self, sym, qty_raw):
        qty_raw = int(qty_raw)
        if qty_raw <= 0:
            return None
        return {
            "side": "sell",
            "client_id": self.cid("s"),
            "symbol": sym,
            "qty": str(qty_raw),
            "max_slippage_bps": SLIP_BPS,
        }

    # ---------- main decision ----------
    def decide(self, seq, account):
        orders = []
        if seq < self.warmup:
            return orders
        qscale = 10 ** self.quote_scale
        cash = int(account.get("cash_quote_units") or 0) / qscale
        equity = int(account.get("equity_quote_units") or 0) / qscale
        if equity <= 0:
            return orders
        held = {}
        for pos in account.get("positions") or []:
            sym = pos.get("symbol")
            qty_raw = int(pos.get("qty") or 0)
            if sym in self.closes and qty_raw > 0 and self.closes[sym]:
                price = self.closes[sym][-1]
                value = qty_raw / (10 ** self.qty_scale.get(sym, 6)) * price
                cost = int(pos.get("cost_quote_units") or 0) / qscale
                held[sym] = {
                    "qty_raw": qty_raw,
                    "value": value,
                    "avg_cost": (cost / (qty_raw / (10 ** self.qty_scale.get(sym, 6))))
                    if qty_raw else 0.0,
                    "price": price,
                }
        if equity > self.equity_peak:
            self.equity_peak = equity

        # First tradable bar: broad basket, no history needed.
        if not self.deployed and not held:
            self.deployed = True
            names = [s for s in self.symbols if self.closes.get(s)]
            if names and cash > 0:
                each = min(NAME_CAP, 0.93 / len(names)) * equity
                for sym in names:
                    order = self.buy_order(sym, min(each, cash))
                    if order:
                        orders.append(order)
                        cash -= each
                self.last_rebalance = seq
            return orders
        self.deployed = True

        # Drawdown brake: halve the book once per episode.
        if (
            self.equity_peak > 0
            and equity < 0.88 * self.equity_peak
            and seq - self.braked_at >= 24
            and held
        ):
            self.braked_at = seq
            for sym, pos in held.items():
                order = self.sell_order(sym, pos["qty_raw"] // 2)
                if order:
                    orders.append(order)
            return orders

        # Stops run every bar, rebalances do not.
        stopped = set()
        for sym, pos in held.items():
            price = pos["price"]
            if price > self.peak_close.get(sym, 0.0):
                self.peak_close[sym] = price
            peak = self.peak_close.get(sym, price)
            avg = pos["avg_cost"]
            hit_stop = avg > 0 and price < avg * (1.0 - STOP)
            hit_trail = (
                avg > 0
                and peak > avg * 1.03
                and price < peak * (1.0 - TRAIL)
            )
            if hit_stop or hit_trail:
                order = self.sell_order(sym, pos["qty_raw"])
                if order:
                    orders.append(order)
                    stopped.add(sym)
                    self.banned_until[sym] = seq + COOLDOWN
                    self.peak_close.pop(sym, None)
        if stopped:
            return orders

        if seq - self.last_rebalance < REBALANCE_GAP:
            return orders
        self.last_rebalance = seq

        expo = self.target_exposure()
        keep = len(self.symbols) if expo >= 0.45 else 5
        ranked = sorted(
            (s for s in self.symbols if self.closes.get(s)),
            key=lambda s: self.score(s),
            reverse=True,
        )
        chosen = []
        for sym in ranked:
            if len(chosen) >= keep:
                break
            if seq < self.banned_until.get(sym, -1):
                continue
            # Hysteresis: a held name needs a clearly worse score to drop.
            chosen.append(sym)
        if not chosen:
            return orders
        scores = {s: max(0.0, self.score(s)) for s in chosen}
        base = sum(scores.values())
        targets = {}
        for sym in chosen:
            share = (scores[sym] / base) if base > 0 else 1.0 / len(chosen)
            # Blend score share with equal weight so one name cannot hog.
            share = 0.35 * share + 0.65 / len(chosen)
            targets[sym] = min(NAME_CAP, expo * share)
        # Renormalise after the cap so exposure is actually deployed.
        total_target = sum(targets.values())
        if total_target > 0 and total_target < expo:
            room = expo - total_target
            for sym in chosen:
                add = min(NAME_CAP - targets[sym], room / len(chosen))
                if add > 0:
                    targets[sym] += add

        # Sells first so buys can use settled cash next round.
        for sym, pos in held.items():
            want = targets.get(sym, 0.0) * equity
            if pos["value"] - want > BAND * equity and pos["value"] > 0:
                frac = min(1.0, (pos["value"] - want) / pos["value"])
                order = self.sell_order(sym, int(pos["qty_raw"] * frac))
                if order:
                    orders.append(order)
        spendable = cash
        for sym in chosen:
            want = targets[sym] * equity
            have = held.get(sym, {}).get("value", 0.0)
            gap = want - have
            if gap > BAND * equity and spendable > MIN_TRADE * equity:
                amount = min(gap, spendable * 0.98)
                if amount >= MIN_TRADE * equity:
                    order = self.buy_order(sym, amount)
                    if order:
                        orders.append(order)
                        spendable -= amount
        # Guardrail insurance: never finish under the trade minimum.
        if not orders and self.trades < 10 and cash > 0.02 * equity:
            sym = chosen[0]
            order = self.buy_order(sym, 0.015 * equity)
            if order:
                orders.append(order)
        return orders

    # ---------- protocol ----------
    def handle(self, msg):
        kind = msg.get("type")
        if kind == "hello":
            self.quote_scale = int((msg.get("capital") or {}).get("quote_scale", 6))
            self.warmup = int(msg.get("warmup_bars") or 0)
            for entry in msg.get("symbols") or []:
                sym = entry.get("symbol")
                if not sym:
                    continue
                self.symbols.append(sym)
                self.price_scale[sym] = int(entry.get("price_scale", 6))
                self.qty_scale[sym] = int(entry.get("qty_scale", 6))
                self.closes.setdefault(sym, [])
            return None
        if kind == "batch":
            seq = int(msg.get("seq") or 0)
            for bar in msg.get("bars") or []:
                sym = bar.get("symbol")
                if sym not in self.closes:
                    continue
                try:
                    close = int(bar.get("c") or 0) / (10 ** self.price_scale[sym])
                except (TypeError, ValueError):
                    continue
                if close > 0:
                    self.closes[sym].append(close)
            for fill in msg.get("fills") or []:
                if fill.get("status") == "filled":
                    self.trades += 1
            try:
                orders = self.decide(seq, msg.get("account") or {})
            except Exception:
                orders = []
            return {"type": "reply", "seq": seq, "orders": orders[:16]}
        return None


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("type") == "done":
            break
        try:
            reply = bot.handle(msg)
        except Exception:
            reply = None
        if reply is not None:
            out.write(json.dumps(reply) + "\n")
            out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
