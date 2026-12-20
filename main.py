#!/usr/bin/env python3
"""Hourly Solana paper-trading bot for agent-fun/bars-replay/v1.

Wire protocol (newline-delimited JSON):
  stdin : {"type":"hello", ...}                       -> no reply
          {"type":"batch","seq":N,"t":ms,"bars":[...],
           "fills":[...],"account":{...}}             -> exactly one reply
          {"type":"done","seq":N,...}                 -> no reply, exit 0
  stdout: {"type":"reply","seq":N,"orders":[...]}     (one line per batch)
  buy order : {"side":"buy","client_id":str,"symbol":str,
               "notional_quote_units":str,"max_slippage_bps":int}
  sell order: {"side":"sell","client_id":str,"symbol":str,
               "qty":str,"max_slippage_bps":int}
Nothing else is ever written to stdout. Paper trading only: no network,
no wallet, no real funds. Deterministic, stdlib only.
"""
import json
import math
import sys

MAX_SLIPPAGE_BPS = 200
PER_SYMBOL_CAP = 0.22          # stay under the 25% max_weight_bps cap
REBALANCE_EVERY = 4            # bars between full rebalances
STOP_LOSS = -0.08             # exit a position down this much vs cost
TAKE_PROFIT = 0.14             # trim a position up this much vs cost
DRAWDOWN_BRAKE = 0.11         # equity drawdown that forces cash
COOLDOWN_BARS = 10             # bars in cash after the brake fires


def _num(value, default=0.0):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _int_str(value):
    """Integer decimal string, clamped at zero, as the schema requires."""
    return str(max(0, int(round(value))))


class Bot:
    def __init__(self):
        self.symbols = []            # ordered universe from hello
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.first_close_ms = None
        self.max_orders = 16
        self.min_notional = 1_000_000
        self.closes = {}             # symbol -> [close prices, oldest first]
        self.last_bar_t = {}         # symbol -> last bar time recorded
        self.batch_count = 0         # scored (non-warmup) batches seen
        self.peak_equity = 0.0
        self.cooldown_until = -1
        self.orders_sent = 0
        self.started = False         # starter basket placed

    # ---- hello -------------------------------------------------------
    def on_hello(self, msg):
        for entry in msg.get("symbols") or []:
            if not isinstance(entry, dict):
                continue
            sym = entry.get("symbol")
            if not isinstance(sym, str) or not sym:
                continue
            if sym not in self.price_scale:
                self.symbols.append(sym)
            self.price_scale[sym] = int(_num(entry.get("price_scale"), 6))
            self.qty_scale[sym] = int(_num(entry.get("qty_scale"), 6))
            self.closes.setdefault(sym, [])
        capital = msg.get("capital") or {}
        if isinstance(capital, dict):
            self.quote_scale = int(_num(capital.get("quote_scale"), 6))
        caps = msg.get("caps") or {}
        if isinstance(caps, dict):
            self.max_orders = max(1, int(_num(caps.get("max_orders_per_bar"), 16)))
        fees = msg.get("fees") or {}
        if isinstance(fees, dict):
            self.min_notional = max(0, int(_num(fees.get("min_notional_quote_units"), 1_000_000)))
        first = msg.get("first_close_ms")
        self.first_close_ms = int(first) if isinstance(first, (int, float)) else None

    # ---- market data -------------------------------------------------
    def record_bars(self, bars):
        rows = [b for b in bars if isinstance(b, dict)]
        rows.sort(key=lambda b: _num(b.get("t")))
        for bar in rows:
            sym = bar.get("symbol")
            if not isinstance(sym, str) or not sym:
                continue
            if sym not in self.price_scale:
                self.symbols.append(sym)
                self.price_scale[sym] = 6
                self.qty_scale[sym] = 6
                self.closes.setdefault(sym, [])
            t = _num(bar.get("t"))
            if self.last_bar_t.get(sym) == t and self.closes[sym]:
                continue  # same bar repeated; keep one close
            close = _num(bar.get("c")) / (10 ** self.price_scale[sym])
            if close <= 0:
                continue
            self.closes[sym].append(close)
            self.last_bar_t[sym] = t
            if len(self.closes[sym]) > 400:
                del self.closes[sym][:-400]

    def price(self, sym):
        hist = self.closes.get(sym) or []
        return hist[-1] if hist else 0.0

    # ---- indicators --------------------------------------------------
    @staticmethod
    def ret(hist, lookback):
        if len(hist) <= lookback or hist[-1 - lookback] <= 0:
            return None
        return hist[-1] / hist[-1 - lookback] - 1.0

    @staticmethod
    def ema(hist, span):
        if not hist:
            return None
        k = 2.0 / (span + 1.0)
        value = hist[0]
        for px in hist[1:]:
            value = px * k + value * (1.0 - k)
        return value

    @staticmethod
    def rsi(hist, period=14):
        if len(hist) <= period:
            return None
        gains = losses = 0.0
        for i in range(len(hist) - period, len(hist)):
            diff = hist[i] - hist[i - 1]
            if diff > 0:
                gains += diff
            else:
                losses -= diff
        if losses <= 0:
            return 100.0 if gains > 0 else 50.0
        return 100.0 - 100.0 / (1.0 + gains / losses)

    @staticmethod
    def volatility(hist, lookback=18):
        if len(hist) < 4:
            return 0.02
        window = hist[-(lookback + 1):]
        rets = [math.log(window[i] / window[i - 1])
                for i in range(1, len(window)) if window[i - 1] > 0]
        if len(rets) < 3:
            return 0.02
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return max(0.002, math.sqrt(var))

    # ---- strategy ----------------------------------------------------
    def target_weights(self):
        """Desired portfolio weights (fraction of equity) per symbol.

        Breadth of the seven-asset universe sets gross exposure; the
        strongest names by blended 6h/18h momentum (volatility-damped)
        share it, and an oversold-but-stabilising name earns a small
        dip sleeve even when breadth is poor. Cash is the default.
        """
        scored = []
        breadth = 0
        for sym in self.symbols:
            hist = self.closes.get(sym) or []
            if len(hist) < 3:
                continue
            r6 = self.ret(hist, min(6, len(hist) - 1)) or 0.0
            r18 = self.ret(hist, min(18, len(hist) - 1)) or 0.0
            trend = self.ema(hist, 12)
            above = trend is not None and hist[-1] > trend
            if above and r18 > 0:
                breadth += 1
            vol = self.volatility(hist)
            score = (0.55 * r6 + 0.45 * r18) / (1.0 + 14.0 * vol)
            scored.append((sym, score, r6, r18, above))
        if not scored:
            return {}
        universe = max(1, len(self.symbols))
        frac = breadth / universe
        if frac >= 0.7:
            gross = 0.40
        elif frac >= 0.55:
            gross = 0.28
        elif frac >= 0.4:
            gross = 0.16
        elif frac >= 0.25:
            gross = 0.08
        else:
            gross = 0.0
        ranked = sorted(scored, key=lambda row: (-row[1], row[0]))
        targets = {}
        leaders = [row for row in ranked if row[1] > 0 and row[2] > 0 and row[3] > 0][:3]
        if gross > 0 and leaders:
            weights = [0.42, 0.33, 0.25][:len(leaders)]
            total_w = sum(weights)
            for row, w in zip(leaders, weights):
                targets[row[0]] = min(PER_SYMBOL_CAP, gross * w / total_w)
        # Dip sleeve: washed-out RSI with the latest bar turning up.
        # Hourly Solana names mean-revert hard after a washout, so this
        # sleeve carries more weight than momentum chasing.
        dips = []
        for sym in self.symbols:
            hist = self.closes.get(sym) or []
            if len(hist) < 16 or sym in targets:
                continue
            r = self.rsi(hist)
            r24 = self.ret(hist, min(24, len(hist) - 1)) or 0.0
            if r is not None and r < 34.0 and hist[-1] > hist[-2] and r24 < 0.02:
                dips.append((r, sym))
        for _r, sym in sorted(dips)[:3]:
            targets[sym] = 0.15
        return targets

    def decide(self, msg):
        """Return the orders list for one batch message."""
        self.record_bars(msg.get("bars") or [])
        t = msg.get("t")
        if (self.first_close_ms is not None and isinstance(t, (int, float))
                and t < self.first_close_ms):
            return []  # warmup bar: learn prices, place no orders
        self.batch_count += 1
        account = msg.get("account") or {}
        if not isinstance(account, dict):
            account = {}
        quote_unit = 10 ** self.quote_scale
        equity = _num(account.get("equity_quote_units")) / quote_unit
        cash = _num(account.get("cash_quote_units")) / quote_unit
        if equity <= 0:
            equity = max(cash, 0.0)
        if equity <= 0:
            return []
        self.peak_equity = max(self.peak_equity, equity)

        positions = {}   # symbol -> (qty_float, value_usd, cost_usd)
        for pos in account.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            sym = pos.get("symbol")
            if not isinstance(sym, str):
                continue
            qty = _num(pos.get("qty")) / (10 ** self.qty_scale.get(sym, 6))
            if qty <= 0:
                continue
            value = qty * self.price(sym)
            cost = _num(pos.get("cost_quote_units")) / quote_unit
            positions[sym] = (qty, value, cost)

        orders = []

        def sell(sym, fraction):
            qty, value, _cost = positions[sym]
            raw_qty = qty * fraction * (10 ** self.qty_scale.get(sym, 6))
            if raw_qty < 1:
                return
            orders.append({
                "side": "sell",
                "client_id": "b%d-%d-%s" % (self.batch_count, len(orders), sym.lower()),
                "symbol": sym,
                "qty": _int_str(raw_qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })

        def buy(sym, usd):
            usd = min(usd, cash * 0.98)
            if usd * quote_unit < max(self.min_notional, 1):
                return
            orders.append({
                "side": "buy",
                "client_id": "b%d-%d-%s" % (self.batch_count, len(orders), sym.lower()),
                "symbol": sym,
                "notional_quote_units": _int_str(usd * quote_unit),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })

        # Drawdown brake: flatten everything and sit in cash a while.
        if (self.peak_equity > 0
                and equity < self.peak_equity * (1.0 - DRAWDOWN_BRAKE)
                and positions):
            for sym in sorted(positions):
                sell(sym, 1.0)
            self.cooldown_until = self.batch_count + COOLDOWN_BARS
            self.peak_equity = equity
            return orders[:self.max_orders]
        if self.batch_count <= self.cooldown_until:
            return []

        # Per-position stops / profit trims run every bar.
        stopped = set()
        for sym in sorted(positions):
            _qty, value, cost = positions[sym]
            if cost <= 0 or value <= 0:
                continue
            pnl = value / cost - 1.0
            r = self.rsi(self.closes.get(sym) or [])
            if pnl <= STOP_LOSS or (r is not None and r > 82.0 and pnl > 0.04):
                sell(sym, 1.0)
                stopped.add(sym)
            elif r is not None and r > 58.0 and pnl > 0.015:
                sell(sym, 1.0)  # dip bounce harvested; back to cash
                stopped.add(sym)
            elif pnl >= TAKE_PROFIT:
                sell(sym, 0.5)

        # Cold start: a light equal-weight starter basket so the bot
        # participates (and trades) while history is still thin.
        history = max((len(self.closes.get(s) or []) for s in self.symbols),
                      default=0)
        if not self.started and not positions and history < 8 and self.symbols:
            self.started = True
            each = equity * 0.18 / len(self.symbols)
            for sym in self.symbols:
                if self.price(sym) > 0:
                    buy(sym, each)
            return orders[:self.max_orders]
        self.started = True

        # Full rebalance on a cadence; stops above already ran.
        if self.batch_count != 1 and self.batch_count % REBALANCE_EVERY != 0:
            return orders[:self.max_orders]
        targets = self.target_weights()
        for sym in sorted(positions):
            if sym in stopped:
                continue
            _qty, value, _cost = positions[sym]
            want = targets.get(sym, 0.0) * equity
            if value > want + max(0.05 * equity, 40.0) and value > 0:
                sell(sym, min(1.0, (value - want) / value))
        for sym in sorted(targets):
            if sym in stopped:
                continue
            have = positions.get(sym, (0.0, 0.0, 0.0))[1]
            want = targets[sym] * equity
            if want > have + max(0.05 * equity, 40.0):
                buy(sym, want - have)
        return orders[:self.max_orders]


def main():
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin.buffer:
        try:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8", "replace"))
            except (ValueError, UnicodeDecodeError):
                continue  # malformed line: no seq to echo, stay silent
            if not isinstance(msg, dict):
                continue
            kind = msg.get("type")
            if kind == "hello":
                bot.on_hello(msg)
            elif kind == "batch":
                seq = msg.get("seq")
                if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
                    continue
                try:
                    orders = bot.decide(msg)
                except Exception:
                    orders = []  # never break the line protocol
                bot.orders_sent += len(orders)
                out.write(json.dumps(
                    {"type": "reply", "seq": seq, "orders": orders},
                    separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                break
            # unknown message types: ignore, emit nothing
        except BrokenPipeError:
            return 0
        except Exception:
            continue
    return 0


if __name__ == "__main__":
    sys.exit(main())
