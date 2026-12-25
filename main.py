#!/usr/bin/env python3
"""Momentum-with-proof pump.fun paper bot (agent-fun/replay/v2).

Idea: most new bonding-curve coins die, so never buy a launch blind.
Wait until a coin has already attracted real SOL, many distinct buyers
and one-sided recent flow, then ride the move with a trailing exit.
Position size is capped well under the harness limit of 1% of the
coin's real SOL reserve, which also keeps price impact small.
Deterministic, no network, no randomness: stdin batches in,
one reply line per batch out.
"""
import json
import math
import sys

LAMPORTS = 1_000_000_000
WINDOW_SLOTS = 54_000          # ~6h at 0.4s/slot
TARGET_DISTINCT = 30           # guardrail needs 20 round trips
MAX_OPEN = 5
TX_FEE = 105_000               # base + priority, lamports
FEE_FRAC = 0.0125              # protocol + creator, approx


class Coin:
    __slots__ = ("mint", "creator", "born", "first_slot", "last_slot",
                 "first_price", "price", "peak", "ema_fast", "ema_slow",
                 "trades", "buy_vol", "sell_vol", "buyers", "creator_sold",
                 "real_sol", "flow_buy", "flow_sell", "flow_slot",
                 "big_sell_slot", "complete")

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.born = None
        self.first_slot = slot
        self.last_slot = slot
        self.first_price = 0.0
        self.price = 0.0
        self.peak = 0.0
        self.ema_fast = 0.0
        self.ema_slow = 0.0
        self.trades = 0
        self.buy_vol = 0
        self.sell_vol = 0
        self.buyers = set()
        self.creator_sold = False
        self.real_sol = 0
        self.flow_buy = 0.0
        self.flow_sell = 0.0
        self.flow_slot = slot
        self.big_sell_slot = -10**9
        self.complete = False

    def set_price(self, virt_sol, virt_tok, real_sol):
        if virt_tok > 0 and virt_sol > 0:
            self.price = virt_sol / virt_tok
            if self.first_price == 0.0:
                self.first_price = self.price
                self.ema_fast = self.price
                self.ema_slow = self.price
            self.peak = max(self.peak, self.price)
        if real_sol:
            self.real_sol = real_sol


class Bot:
    def __init__(self):
        self.coins = {}
        self.held = {}          # mint -> dict(entry_slot, stage, peak_ratio)
        self.positions = {}     # mint -> (token_amount, cost_lamports)
        self.pending = {}       # client_id -> (side, mint)
        self.pending_mints = set()
        self.attempted = set()
        self.bought = set()
        self.sold = set()
        self.blacklist = {}     # mint -> until slot
        self.cash = 10 * LAMPORTS
        self.first_slot = None
        self.counter = 0
        self.candidates = {}

    # ---------- bookkeeping ----------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def handle_fills(self, fills, slot):
        for f in fills:
            cid = f.get("client_id", "")
            pend = self.pending.pop(cid, None)
            if pend:
                self.pending_mints.discard(pend[1])
            mint = f.get("mint")
            if f.get("status") == "filled":
                if f.get("side") == "buy":
                    self.bought.add(mint)
                    self.held.setdefault(
                        mint, {"entry_slot": slot, "stage": 0,
                               "peak_ratio": 1.0})
                elif f.get("side") == "sell" and mint not in self.positions:
                    self.sold.add(mint)
            elif f.get("side") == "buy":
                # A failed buy still costs fees; never chase that mint again.
                self.blacklist[mint] = slot + WINDOW_SLOTS

    def sync_account(self, account):
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {}
        for p in account.get("positions", []):
            self.positions[p["mint"]] = (int(p["token_amount"]),
                                          int(p["cost_lamports"]))
        for mint in list(self.held):
            if mint not in self.positions and mint not in self.pending_mints:
                self.sold.add(mint)
                del self.held[mint]

    # ---------- market data ----------
    def on_event(self, ev, slot):
        kind = ev.get("event")
        mint = ev.get("mint")
        if not mint:
            return
        c = self.coin(mint, int(ev.get("slot") or slot))
        c.last_slot = slot
        if kind == "CreateEvent":
            c.creator = ev.get("creator") or ev.get("user")
            c.born = slot
            c.set_price(int(ev.get("virtual_quote_reserves") or
                            ev.get("virtual_sol_reserves") or 0),
                        int(ev.get("virtual_token_reserves") or 0), 0)
        elif kind == "CompleteEvent":
            c.complete = True
        elif kind == "TradeEvent":
            eslot = int(ev.get("slot") or slot)
            c.last_slot = eslot
            if c.creator is None:
                c.creator = ev.get("creator")
            c.set_price(int(ev.get("virtual_quote_reserves") or
                            ev.get("virtual_sol_reserves") or 0),
                        int(ev.get("virtual_token_reserves") or 0),
                        int(ev.get("real_quote_reserves") or
                            ev.get("real_sol_reserves") or 0))
            if c.price > 0:
                c.ema_fast += 0.18 * (c.price - c.ema_fast)
                c.ema_slow += 0.045 * (c.price - c.ema_slow)
            amount = int(ev.get("quote_amount") or ev.get("sol_amount") or 0)
            # Decayed recent flow: half-life ~700 slots (~5 minutes).
            decay = 0.5 ** (max(0, eslot - c.flow_slot) / 700.0)
            c.flow_buy *= decay
            c.flow_sell *= decay
            c.flow_slot = eslot
            c.trades += 1
            if ev.get("is_buy"):
                c.buy_vol += amount
                c.flow_buy += amount
                if len(c.buyers) < 160:
                    c.buyers.add(ev.get("user"))
            else:
                c.sell_vol += amount
                c.flow_sell += amount
                if ev.get("user") and ev.get("user") == c.creator:
                    c.creator_sold = True
                if c.real_sol and amount > 0.12 * c.real_sol:
                    c.big_sell_slot = eslot
            self.maybe_candidate(c, eslot)

    def on_mark(self, mark):
        c = self.coin(mark["mint"], int(mark.get("slot") or 0))
        c.set_price(int(mark.get("virtual_quote_reserves") or 0),
                    int(mark.get("virtual_token_reserves") or 0),
                    int(mark.get("real_quote_reserves") or 0))

    # ---------- entry logic ----------
    def relax_level(self, slot):
        """0 = strict, 1/2 = loosen so the 20-coin guardrail is met."""
        if self.first_slot is None:
            return 0
        frac = (slot - self.first_slot) / WINDOW_SLOTS
        done = len(self.bought)
        if frac > 0.55 and done < 12:
            return 2
        if frac > 0.30 and done < 8:
            return 1
        if frac > 0.75 and done < TARGET_DISTINCT:
            return 2
        return 0

    def maybe_candidate(self, c, slot):
        if (c.mint in self.attempted or c.mint in self.held
                or c.mint in self.pending_mints or c.complete
                or c.creator_sold or c.price <= 0):
            return
        if self.blacklist.get(c.mint, 0) > slot:
            return
        open_slots = MAX_OPEN - len(self.held) - len(
            [1 for s, _ in self.pending.values() if s == "buy"])
        if open_slots <= 0:
            return
        level = self.relax_level(slot)
        real = c.real_sol / LAMPORTS
        total_vol = c.buy_vol + c.sell_vol
        if total_vol <= 0:
            return
        buy_share = c.buy_vol / total_vol
        flow_total = c.flow_buy + c.flow_sell
        flow_share = c.flow_buy / flow_total if flow_total else 0.0
        extension = c.price / c.first_price if c.first_price else 1.0
        age = slot - (c.born if c.born is not None else c.first_slot)

        if level == 0:
            ok = (2.5 <= real <= 68 and c.trades >= 14
                  and len(c.buyers) >= 7 and buy_share >= 0.60
                  and flow_share >= 0.63 and 1.12 <= extension <= 4.5
                  and c.ema_fast > c.ema_slow * 1.02
                  and c.flow_buy >= 0.35 * LAMPORTS
                  and c.price <= 1.35 * c.ema_fast
                  and c.price >= 0.80 * c.peak
                  and slot - c.big_sell_slot > 600 and age >= 120)
        elif level == 1:
            ok = (1.8 <= real <= 72 and c.trades >= 10
                  and len(c.buyers) >= 5 and buy_share >= 0.56
                  and flow_share >= 0.58 and 1.06 <= extension <= 5.5
                  and c.ema_fast > c.ema_slow
                  and c.price >= 0.72 * c.peak
                  and slot - c.big_sell_slot > 300)
        else:
            ok = (1.2 <= real <= 76 and c.trades >= 7
                  and len(c.buyers) >= 4 and buy_share >= 0.52
                  and flow_share >= 0.54 and extension >= 1.02
                  and c.price >= 0.65 * c.peak)
        if not ok:
            return
        score = (1.6 * math.log(max(extension, 1.01))
                 + 2.2 * (flow_share - 0.5)
                 + 1.2 * (buy_share - 0.5)
                 + 0.25 * math.log1p(len(c.buyers))
                 + 0.35 * math.log1p(real)
                 - 0.5 * max(0.0, extension - 3.0))
        self.candidates[c.mint] = (score, level)

    def buy_orders(self, slot):
        orders = []
        free = MAX_OPEN - len(self.held) - len(
            [1 for s, _ in self.pending.values() if s == "buy"])
        ranked = sorted(self.candidates.items(),
                        key=lambda kv: (-kv[1][0], kv[0]))
        for mint, (score, level) in ranked:
            if free <= 0 or len(orders) >= 12:
                break
            c = self.coins[mint]
            base = 0.30 if level == 0 else 0.16 if level == 1 else 0.07
            size = base * min(1.25, max(0.6, 0.75 + 0.35 * score))
            size = min(size, 0.0085 * c.real_sol / LAMPORTS,
                       self.cash / LAMPORTS * 0.30)
            lamports = int(size * LAMPORTS)
            if lamports < 30_000_000:      # below 0.03 SOL fees dominate
                continue
            self.counter += 1
            cid = "b%d" % self.counter
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(lamports),
                           "max_slippage_bps": 1000})
            self.pending[cid] = ("buy", mint)
            self.pending_mints.add(mint)
            self.attempted.add(mint)
            self.cash -= lamports + TX_FEE
            free -= 1
        return orders

    # ---------- exit logic ----------
    def sell_orders(self, slot):
        orders = []
        elapsed = slot - self.first_slot if self.first_slot else 0
        for mint, meta in list(self.held.items()):
            if mint in self.pending_mints or mint not in self.positions:
                continue
            c = self.coins.get(mint)
            tokens, cost = self.positions[mint]
            if tokens <= 0 or cost <= 0:
                continue
            reason = None
            fraction = 1.0
            slip = 1500
            if c is None or c.price <= 0:
                if elapsed > WINDOW_SLOTS - 2500:
                    reason = "end"
                else:
                    continue
            else:
                value = tokens * c.price * (1 - FEE_FRAC) - TX_FEE
                ratio = value / cost
                meta["peak_ratio"] = max(meta["peak_ratio"], ratio)
                held_slots = slot - meta["entry_slot"]
                if c.complete or c.creator_sold:
                    reason, slip = "rug", 3000
                elif ratio <= 0.74:
                    reason, slip = "stop", 2500
                elif meta["peak_ratio"] >= 1.45 and \
                        ratio <= meta["peak_ratio"] * 0.66:
                    reason = "trail"
                elif ratio >= 4.0:
                    reason = "target"
                elif ratio >= 2.2 and meta["stage"] == 0:
                    reason, fraction = "partial", 0.5
                elif slot - c.last_slot > 2500:
                    reason = "stale"
                elif held_slots > 9000 and ratio < 1.5:
                    reason = "time"
                elif held_slots > 4500 and ratio < 1.12:
                    reason = "time"
                elif elapsed > WINDOW_SLOTS - 2500:
                    reason = "end"
            if not reason:
                continue
            amount = int(tokens * fraction)
            if amount <= 0:
                continue
            if fraction < 1.0:
                meta["stage"] = 1
            self.counter += 1
            cid = "s%d" % self.counter
            orders.append({"side": "sell", "client_id": cid, "mint": mint,
                           "token_amount": str(amount),
                           "max_slippage_bps": slip})
            self.pending[cid] = ("sell", mint)
            self.pending_mints.add(mint)
        return orders

    def prune(self, slot):
        if len(self.coins) <= 7000:
            return
        for mint in list(self.coins):
            c = self.coins[mint]
            if mint not in self.held and slot - c.last_slot > 9000:
                del self.coins[mint]

    # ---------- main loop ----------
    def run(self):
        out = sys.stdout
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            kind = msg.get("type")
            if kind == "hello":
                cap = msg.get("capital", {}).get("lamports")
                if cap:
                    self.cash = int(cap)
                continue
            if kind == "done":
                break
            if kind != "batch":
                continue
            slot = int(msg.get("slot") or 0)
            if self.first_slot is None:
                self.first_slot = slot
            self.sync_account(msg.get("account", {}))
            self.handle_fills(msg.get("fills", []), slot)
            self.candidates = {}
            for ev in msg.get("events", []):
                self.on_event(ev, slot)
            for mark in msg.get("marks", []):
                self.on_mark(mark)
            orders = self.sell_orders(slot) + self.buy_orders(slot)
            self.prune(slot)
            out.write(json.dumps({"type": "reply", "seq": msg.get("seq", 0),
                                  "orders": orders[:16]}) + "\n")
            out.flush()


if __name__ == "__main__":
    Bot().run()
