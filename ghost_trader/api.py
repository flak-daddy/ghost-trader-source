"""The application object and every call the UI makes. Each public `api_*` method takes JSON-able keyword
arguments and returns JSON-able data. Rule failures come back as {'error': message}."""
import datetime as dt
import json
import logging
import math
import subprocess
import threading
import time
from pathlib import Path

from . import SYMBOL, __version__, alerts, config, csvout, db as dbm, events, indicators, ivhist, manual, marketcal, notify, perf, timeutil, watch, wheel
from .ledger import Ledger, TradeError, cents, money, strike_txt
from .market import DemoProvider, Quotes, Rates, YahooProvider, ncdf
from .startup import Startup

log = logging.getLogger("ghost_trader.api")

ACTION_TXT = {"sell_to_open": "SELL TO OPEN", "buy_to_open": "BUY TO OPEN", "buy_to_close": "BUY TO CLOSE",
              "sell_to_close": "SELL TO CLOSE", "buy_shares": "BUY", "sell_shares": "SELL"}


def order_line(o):
    """A broker-style line for a ticket, e.g. SELL TO OPEN 1 TQQQ 12/11/2026 47.00 PUT · LIMIT 1.15 · DAY.
    Text only: for getting used to how a real order reads. Nothing here sends anything anywhere (v1.24.0)."""
    act = ACTION_TXT.get(o.get("action"), str(o.get("action", "")).upper())
    sym = (o.get("symbol") or SYMBOL).upper()
    if str(o.get("action", "")).endswith("shares"):
        s = f"{act} {o['qty']} {sym}"
    else:
        d = dt.date.fromisoformat(o["expiry"])
        s = f"{act} {o['qty']} {sym} {d.month:02d}/{d.day:02d}/{d.year} {float(o['strike']):.2f} {str(o['type']).upper()}"
    px = o.get("price")
    return s + (f" · LIMIT {float(px):.2f}" if px else "") + " · DAY"


def _fmt_ts(ts):
    t = timeutil.parse(ts) if isinstance(ts, str) else ts
    c, e = t.astimezone(timeutil.CT), t.astimezone(timeutil.ET)
    clock = lambda x: x.strftime("%I:%M %p").lstrip("0")  # noqa: E731
    return {"d": c.strftime("%b ") + str(c.day) + ", " + clock(c), "et": clock(e), "day": c.date().isoformat()}


class App:
    def __init__(self, demo=False, provider=None):
        self.demo = demo
        self.settings = config.Settings()
        self.db = dbm.DB(config.db_path())
        self.led = Ledger(self.db, self.settings)
        self.provider = provider or (DemoProvider() if demo else YahooProvider())
        self.rates = Rates(self.db, self.settings, self.provider)
        self.quotes = Quotes(self.db, self.provider, self.rates)
        self.ind = indicators.Indicators(self.provider)
        self.ind.on_refresh = self._check_alerts
        self._warnings_read = False
        self.startup = Startup(self)
        self.data_asof = None
        self.loaded = threading.Event()
        self.last_beat = time.time()
        self.window = None          # set by window.py: object with save_dialog(name) -> path|None
        self.restart_requested = False
        self.on_restart = None

    # ------------------------------------------------------------------ plumbing
    def backup(self, label="startup"):
        return dbm.rotate_backups(self.db, config.data_dir() / "backups", 30, label)

    def restore_backup(self, path):
        self.db.close()
        dbm.restore_backup(path, config.db_path())

    def request_restart(self):
        self.restart_requested = True
        if self.on_restart:
            threading.Timer(1.2, self.on_restart).start()

    def led_event_safe(self, kind, title, detail, warning=False):
        try:
            self.led.event(kind, title, detail, warning=warning)
        except Exception:  # noqa: BLE001
            log.exception("event log failed")

    def log_error(self, title, what, did, todo, tech=None, warning=False):
        log.error("%s: %s | %s", title, what, tech or "")
        detail = what
        self.led.event("Error" if not warning else "Warning", title, detail,
                       {"what": what, "did": did, "todo": todo, "log": "logs/ghost-trader.log"},
                       error=not warning, warning=warning)

    def marks(self):
        out = {}
        for p in self.led.positions():
            try:
                q = self.quotes.quote(p["expiry"], p["type"], p["strike"], fresh=False, symbol=p["symbol"])
                if q:
                    out[str(p["id"])] = q["mid"]
            except Exception:  # noqa: BLE001
                pass
        return out

    def _sync_held(self):
        """Keep the ledger's prices for held non-TQQQ symbols current (cached a minute), so account value is right."""
        try:
            held = [s for s in self.led.holdings() if s != SYMBOL]
        except Exception:  # noqa: BLE001
            return
        for s in held:
            try:
                self.led.set_price(s, self.quotes.symbol_quote(s)["last"])
            except Exception as e:  # noqa: BLE001
                log.warning("held price %s: %s", s, e)

    def price(self):
        self._sync_held()
        try:
            return self.quotes.underlying()["price"]
        except Exception:  # noqa: BLE001
            r = self.db.one("SELECT close FROM prices WHERE symbol=? ORDER BY day DESC LIMIT 1", (SYMBOL,))
            return r[0] if r else None

    def spot(self, symbol=None):
        """Latest price of `symbol` (TQQQ by default); falls back to the ledger's last price."""
        if not symbol or symbol == SYMBOL:
            return self.price()
        try:
            return self.quotes.symbol_quote(symbol)["last"]
        except Exception:  # noqa: BLE001
            try:
                return self.led.price_of(symbol)
            except Exception:  # noqa: BLE001
                return None

    # ------------------------------------------------------------------ boot / lifecycle
    def api_boot(self):
        return {"version": __version__, "demo": self.demo, "theme": self.settings.get("theme"),
                "auto_refresh": self.settings.get("auto_refresh"),
                "ind_ranges": self.settings.get("ind_ranges"), "out_range": self.settings.get("out_range"),
                "ind_trades": bool(self.settings.get("ind_trades")),
                "provider": self.provider.name, "symbol": SYMBOL}

    def api_loaded(self):
        self.loaded.set()
        self.last_beat = time.time()
        self.startup.start()
        return {"ok": True}

    def api_gate_answer(self, answer):
        self.gate_answer = answer
        g = getattr(self, "gate", None)
        if g:
            g.set()
        return {"ok": True}

    def api_heartbeat(self):
        self.last_beat = time.time()
        return {"ok": True, "restarting": self.restart_requested}

    def api_startup_status(self):
        return self.startup.status()

    def api_startup_resolve(self, issue_id, choice, value=None):
        return {"ok": self.startup.resolve(issue_id, choice, value)}

    def api_report(self):
        r = self.db.one("SELECT * FROM reports ORDER BY id DESC LIMIT 1")
        if not r:
            return {"steps": self.startup.steps, "started": None}
        d = json.loads(r["data"])
        st = timeutil.parse(d["started"])
        took = (timeutil.parse(d["finished"]) - st).total_seconds()
        d["when"] = st.astimezone(timeutil.CT).strftime("%a %b ") + str(st.astimezone(timeutil.CT).day) + ", " + \
            timeutil.fmt_ct(st)
        d["took"] = f"{took:.0f} s"
        return d

    # ------------------------------------------------------------------ header + portfolio
    def _market(self):
        now = timeutil.now()
        status, lbl = marketcal.market_status(now)
        lc = marketcal.last_close_dt(now)
        return {"open": status == "open", "label": lbl,
                "close_txt": timeutil.fmt_ct(lc, with_et=True)}

    def api_state(self):
        self.ind.warm()
        self._earnings_refresh()
        S = self.price()
        r = self.led.run()
        u = {}
        try:
            u = self.quotes.underlying()
        except Exception:  # noqa: BLE001
            pass
        out = {"run": None, "price": S, "prev_close": u.get("prev_close"), "price_stale": u.get("stale", True),
               "market": self._market(), "version": __version__, "demo": self.demo,
               "data_asof": timeutil.fmt_ct(self.data_asof) if self.data_asof else None,
               "errors": self.db.val("SELECT COUNT(*) FROM events WHERE (run_id=? OR run_id IS NULL) AND is_error=1 "
                                     "AND id>?", (r["id"] if r else -1, self._read_through()), 0)}
        if not r:
            return out
        b = self.led.breakdown(S or 0)
        pos = []
        today = timeutil.today_ct()
        for p in self.led.positions():
            q = None
            try:
                q = self.quotes.quote(p["expiry"], p["type"], p["strike"], fresh=False, symbol=p["symbol"])
            except Exception:  # noqa: BLE001
                pass
            Sp = S if p["symbol"] == SYMBOL else self.spot(p["symbol"])
            mark = q["mid"] if q else None
            sign = 1 if p["side"] == "short" else -1
            pnl = cents((p["open_price"] - mark) * 100 * p["open_qty"]) * sign if mark is not None else None
            prem = cents(p["open_price"]) * 100 * p["open_qty"]
            dte = (dt.date.fromisoformat(p["expiry"]) - today).days
            dist = (Sp - p["strike"]) / p["strike"] if Sp else None
            otm = (Sp > p["strike"]) if p["type"] == "put" else (Sp < p["strike"]) if Sp else None
            pos.append({**_pubpos(p), "mark": mark, "bid": q and q["bid"], "ask": q and q["ask"], "pnl_c": pnl,
                        "pnl_pct": (pnl / prem) if (pnl is not None and prem) else None,
                        "dte": dte, "dist": dist, "otm": otm, "quote_stale": q["stale"] if q else True})
        # alerts
        alerts = []
        mon = today - dt.timedelta(days=today.weekday())
        sun = mon + dt.timedelta(days=6)
        for p in pos:
            if dt.date.fromisoformat(p["expiry"]) <= sun:
                alerts.append({"kind": "expiring", "pos": p})
        for p in pos:
            if p["type"] == "put" and p["side"] == "short" and p.get("dist") is not None and p["dist"] < 0.03:
                alerts.append({"kind": "near", "pos": p})
        lots = [dict(lt) for lt in self.led.lots()]
        for lt in lots:
            lt["acquired"] = timeutil.fmt_date(lt["acquired_day"])
        for h in b["holdings"]:       # day change for the symbols besides TQQQ
            h["prev"] = h["chg"] = None
            if h["symbol"] != SYMBOL:
                try:
                    h["prev"] = self.quotes.symbol_quote(h["symbol"]).get("prev_close")
                    h["chg"] = h["price"] / h["prev"] - 1 if h["prev"] and h["price"] else None
                except Exception:  # noqa: BLE001
                    pass
        nxt = marketcal.next_pay_date(today - dt.timedelta(days=1))
        ex_div = None
        try:
            ex_div = self.provider.next_ex_dividend()
        except Exception:  # noqa: BLE001
            pass
        if ex_div and 0 <= (ex_div - today).days <= 7:
            for p in pos:
                if p["type"] == "call" and p["side"] == "short" and S and S > p["strike"] \
                        and dt.date.fromisoformat(p["expiry"]) >= ex_div:
                    alerts.append({"kind": "exdiv", "pos": p, "ex": timeutil.fmt_date(ex_div)})
        out.update({
            "run": {"id": r["id"], "start_day": r["start_day"], "start_txt": dt.date.fromisoformat(r["start_day"]).strftime("%b %-d, %Y"),
                    "start_cash_c": r["start_cash_c"]},
            "bal": b, "positions": pos, "lots": lots, "alerts": alerts,
            "shares": self.led.shares(), "locked": self.led.locked_shares(), "avg_cost": self.led.avg_cost(),
            "premium_c": self.led.premium_collected_c(), "interest_c": self.led.interest_earned_c(),
            "dividends_c": self.led.dividends_c(),
            "next_pay": timeutil.fmt_exp(nxt) if nxt else None,
            "warnings": [] if self._warnings_read else self.startup.warnings,
            "long_options": bool(self.settings.get("long_options")),
            "tags": self._all_tags(),
        })
        return out

    # ------------------------------------------------------------------ chain
    @staticmethod
    def _is_friday_exp(d):
        """A Friday expiration, or the Thursday it moves to when Friday is a market holiday."""
        return d.weekday() == 4 or (d.weekday() == 3 and not marketcal.is_trading_day(d + dt.timedelta(days=1)))

    def _exp_groups(self, exps):
        """Dropdown groups, in the order shown: this week, then every Friday (weekly and monthly), then the other
        weekdays (Mon/Wed on the big ETFs), then LEAPS. Each group is in date order."""
        today = timeutil.today_ct()
        mon = today - dt.timedelta(days=today.weekday())
        groups = {"This week": [], "Fridays": [], "Other days": [], "LEAPS": []}
        for e in exps:
            d = dt.date.fromisoformat(e)
            if d < mon + dt.timedelta(days=7):
                g = "This week"
            elif (d - today).days > 270:
                g = "LEAPS"
            elif self._is_friday_exp(d):
                g = "Fridays"
            else:
                g = "Other days"
            groups[g].append({"exp": e, "label": timeutil.fmt_exp(e), "dte": (d - today).days})
        return [[k, v] for k, v in groups.items() if v]

    def _default_exp(self, exps):
        today = timeutil.today_ct()
        last = self.settings.get("chain_exp")
        if last in exps:
            return last
        for e in exps:
            d = dt.date.fromisoformat(e)
            if (d - today).days >= 7 and d.weekday() in (3, 4):
                return e
        return exps[0] if exps else None

    def _chain_symbol(self, symbol):
        """(symbol, error) for the Chain tab: a stock or ETF Yahoo has options for. Remembered between visits."""
        s = watch.clean_symbol(symbol) if symbol else (self.settings.get("chain_symbol") or SYMBOL)
        if not s:
            return None, "That doesn't look like a ticker. Use letters, like SPY or BRK-B."
        if watch.is_index(s):
            return None, f"{s} is an index. Options here are on stocks and ETFs."
        return s, None

    def api_chain(self, expiry=None, view=None, symbol=None):
        sym, err = self._chain_symbol(symbol)
        if err:
            return {"error": err, "symbol": self.settings.get("chain_symbol") or SYMBOL}
        if sym != SYMBOL:
            try:
                self.quotes.symbol_quote(sym)          # must be something Yahoo has a quote for
            except Exception as e:  # noqa: BLE001
                return {"error": f"Couldn't find {sym}: {e}", "symbol": sym}
        if symbol and sym != (self.settings.get("chain_symbol") or SYMBOL):
            self.settings.update(chain_symbol=sym, chain_exp=None)
        try:
            exps = self.quotes.expirations(symbol=sym)
        except Exception as e:  # noqa: BLE001
            return {"error": f"{sym} has no options list: {e}", "symbol": sym}
        if expiry and expiry not in exps:
            exps = sorted(set(exps) | {expiry})
        e = expiry or self._default_exp(exps)
        if expiry:
            self.settings.update(chain_exp=expiry)
        if view:
            self.settings.update(chain_view=view)
        try:
            c = self.quotes.chain(e, symbol=sym)
        except Exception as ex:  # noqa: BLE001
            return {"error": str(ex), "groups": self._exp_groups(exps), "expiry": e, "symbol": sym}
        if sym == SYMBOL:
            u = self.quotes.underlying()
        else:
            sq = self.quotes.symbol_quote(sym)
            u = {"price": sq["last"], "prev_close": sq.get("prev_close")}
        held = [_pubpos(p) for p in self.led.positions() if p["expiry"] == e and p["symbol"] == sym] if self.led.run() else []
        rows = {}
        for x in c["rows"]:
            rows.setdefault(x["strike"], {})[x["type"]] = {k: x.get(k) for k in ("bid", "ask", "mid", "delta", "iv", "volume")}
        strikes = [{"k": k, "call": v.get("call"), "put": v.get("put")} for k, v in sorted(rows.items())]
        return {"symbol": sym, "expiry": e, "label": timeutil.fmt_exp(e), "groups": self._exp_groups(exps), "strikes": strikes,
                "price": u["price"], "prev_close": u.get("prev_close"), "stale": c["stale"] or not self._market()["open"],
                "asof": timeutil.fmt_ct(c["asof"]), "market": self._market(), "held": held,
                "view": self.settings.get("chain_view") or "both", "error": c.get("error")}

    # ------------------------------------------------------------------ command palette (v1.22.0)
    def api_expirations(self, symbol=None):
        """Upcoming expirations for the command palette's contract search. Read-only."""
        sym = watch.clean_symbol(symbol) if symbol else SYMBOL
        try:
            exps = [e for e in self.quotes.expirations(symbol=sym or SYMBOL) if e >= timeutil.today_ct().isoformat()][:16]
        except Exception as e:  # noqa: BLE001
            return {"error": f"No expiration list: {e}", "items": []}
        today = timeutil.today_ct()
        return {"items": [{"exp": e, "label": timeutil.fmt_exp(e), "dte": (dt.date.fromisoformat(e) - today).days,
                           "words": dt.date.fromisoformat(e).strftime("%b %B %-d %A").lower()} for e in exps]}

    # ------------------------------------------------------------------ chain heat map (v1.21.0)
    MAP_EXPIRIES = 8
    MAP_BAND = 0.15

    def api_chain_map(self, symbol=None):
        """The strike x expiration map under the Chain: for the next few expirations and the strikes within about 15%
        of TQQQ, each short put's and call's annualized return, chance of expiring worthless, IV and volume. Read-only."""
        if not self.led.run():
            return {"error": "Start a run first."}
        sym, err = self._chain_symbol(symbol)
        if err:
            return {"error": err}
        S = self.spot(sym)
        if not S:
            return {"error": f"No {sym} price yet."}
        today = timeutil.today_ct()
        rate = self.rates.for_day(today) or 0.0
        try:
            exps = [e for e in self.quotes.expirations(symbol=sym) if e >= today.isoformat()][:self.MAP_EXPIRIES]
        except Exception as e:  # noqa: BLE001
            return {"error": f"No expiration list: {e}"}
        held = {}
        for p in self.led.positions():
            if p["symbol"] == sym:
                held[(p["expiry"], p["type"], p["strike"])] = p["id"]
        lo, hi = S * (1 - self.MAP_BAND), S * (1 + self.MAP_BAND)
        cols, cells, strikes, stale, asof = [], {"put": {}, "call": {}}, set(), False, None
        for e in exps:
            try:
                c = self.quotes.chain(e, symbol=sym)
            except Exception as ex:  # noqa: BLE001
                log.warning("chain map %s: %s", e, ex)
                continue
            stale = stale or bool(c.get("stale"))
            asof = min(asof, c["asof"]) if asof else c["asof"]
            dte = (dt.date.fromisoformat(e) - today).days
            cols.append({"expiry": e, "label": timeutil.fmt_exp(e), "short": dt.date.fromisoformat(e).strftime("%b %-d"), "dte": dte})
            for x in c["rows"]:
                k, typ = x["strike"], x["type"]
                if not (lo <= k <= hi) or (x.get("bid") or 0) <= 0:
                    continue
                q = {"bid": x["bid"], "ask": x["ask"], "mid": x.get("mid") or round((x["bid"] + x["ask"]) / 2, 2)}
                px = self.default_fill(q, "sell")
                base = k * 100 if typ == "put" else S * 100
                intr = (k * 100 * rate / 100 * max(dte, 0) / 365) if typ == "put" else 0
                ret = (px * 100 + intr) / base if base else 0
                ch = self._chances(typ, S, k, px, dte, x.get("iv"), rate)
                cells[typ].setdefault(e, {})[f"{k:g}"] = {
                    "bid": x["bid"], "ask": x["ask"], "mid": px, "iv": x.get("iv"), "vol": x.get("volume"),
                    "ann": ret * 365 / max(dte, 1), "ret": ret, "worthless": ch and ch["worthless"],
                    "held": held.get((e, typ, k))}
                strikes.add(k)
        return {"symbol": sym, "price": S, "cols": cols, "strikes": sorted(strikes), "cells": cells,
                "asof": asof and timeutil.fmt_ct(asof), "stale": stale or not self._market()["open"]}

    # ------------------------------------------------------------------ ticket
    def _trade_symbol(self, o):
        """Normalize the order's symbol in place. Returns an error text for something that can't be traded."""
        s = watch.clean_symbol(o.get("symbol") or SYMBOL)
        if not s:
            return "That doesn't look like a ticker. Use letters, like SPY or BRK-B."
        if watch.is_index(s):
            return f"{s} is an index, which can be watched but not bought. Pick a stock or ETF."
        o["symbol"] = s
        return None

    def _quote_for(self, o, fresh):
        if o["action"] in ("buy_shares", "sell_shares"):
            return self.quotes.symbol_quote(o.get("symbol") or SYMBOL, fresh=fresh)
        if o.get("position_id") and o["action"] in ("buy_to_close", "sell_to_close"):
            p = self.led.position(int(o["position_id"]))
            o.update(type=p["type"], expiry=p["expiry"], strike=p["strike"], symbol=p["symbol"])
        return self.quotes.quote(o["expiry"], o["type"], o["strike"], fresh=fresh, symbol=o.get("symbol") or SYMBOL)

    @staticmethod
    def default_fill(q, side):
        if side == "sell":
            return q["mid"]
        return round((q["mid"] + q["ask"]) / 2 + 1e-9, 2)

    @staticmethod
    def _chances(type_, S, K, px, dte, iv, rate, iv_src=None):
        """Chance of profit at expiration and chance the short option expires worthless, from implied volatility
        (lognormal, risk-neutral). Estimates, not predictions. None when there isn't enough to go on."""
        if not (S and K and iv and iv > 0) or dte is None or dte < 0:
            return None
        T = max(dte, 0.5) / 365
        r = (rate or 0) / 100
        sd = iv * math.sqrt(T)
        info = {"iv": iv, "iv_src": iv_src, "S": round(S, 2), "dte": dte}

        def above(x):  # P(S_T > x)
            return ncdf((math.log(S / x) + (r - iv * iv / 2) * T) / sd) if x > 0 else 1.0
        info["touch"] = App._touch(type_, S, K, T, r, iv)
        if type_ == "put":
            be = K - px
            return {"profit": above(be), "worthless": above(K), "breakeven": round(be, 2), **info}
        be = K + px
        return {"profit": 1 - above(be), "worthless": 1 - above(K), "breakeven": round(be, 2), **info}

    @staticmethod
    def _touch(type_, S, K, T, r, iv):
        """Chance TQQQ trades at the strike, from the side it's on now toward the money (down to a put's strike, up
        to a call's), at some point before expiration (lognormal, risk-neutral, reflection principle). 1 when it's
        already through the strike."""
        if not (S and K and T > 0 and iv > 0):
            return None
        if (type_ == "put" and S <= K) or (type_ == "call" and S >= K):
            return 1.0
        mu, sd = r - iv * iv / 2, iv * math.sqrt(T)
        h = math.log(K / S)
        e = math.exp(max(min(2 * mu * h / (iv * iv), 50), -50))
        if h < 0:   # strike below: chance the low touches it
            p = ncdf((h - mu * T) / sd) + e * ncdf((h + mu * T) / sd)
        else:       # strike above: chance the high touches it
            p = ncdf((-h + mu * T) / sd) + e * ncdf((-h - mu * T) / sd)
        return max(0.0, min(1.0, p))

    def api_ticket(self, order, fresh=False):
        """Quote + rule check + effects + compare tables for the ticket side panel."""
        self.ind.warm()
        o = dict(order)
        err = self._trade_symbol(o)
        if err:
            return {"error": err}
        try:
            q = self._quote_for(o, fresh)
        except Exception as e:  # noqa: BLE001
            return {"error": f"Couldn't get a quote for {o['symbol']}: {e}"}
        S = self.spot(o["symbol"])
        side = "sell" if o["action"] in ("sell_to_open", "sell_to_close", "sell_shares") else "buy"
        if q and o.get("price") in (None, ""):
            o["price"] = self.default_fill(q, side)
        chk = self.led.check(o, q, S)
        out = {"order": {**o, "price": o.get("price")}, "quote": q, "check": {k: chk[k] for k in ("ok", "msg", "warn")},
               "effects": chk["effects"], "price": S, "market": self._market(), "default_fill": q and self.default_fill(q, side),
               "symbol": o["symbol"], "sym_price": q and q.get("last"), "sym_prev": q and q.get("prev_close"),
               "held": self.led.shares(o["symbol"]) if self.led.run() else 0,
               "free": self.led.free_shares(o["symbol"]) if self.led.run() else 0}
        if q and q.get("asof"):
            out["quote_txt"] = timeutil.fmt_ct(q["asof"], with_et=False)
            out["too_old"] = self.quotes.is_too_old(q["asof"])
            if out["too_old"]:
                out["check"] = {"ok": False, "msg": "These quotes are more than 15 minutes old. Click Refresh quote.",
                                "warn": None}
        try:
            out["order_line"] = order_line({**o, **chk["order"]}) if out["check"]["ok"] else ""
        except (KeyError, TypeError, ValueError):
            out["order_line"] = ""
        if o["action"].endswith("shares"):
            return out
        rate = self.rates.for_day(timeutil.today_ct()) or 0.0
        e = dt.date.fromisoformat(o["expiry"])
        dte = (e - timeutil.today_ct()).days
        out["dte"] = dte
        out["rate"] = rate
        k = float(o["strike"])
        qty = chk["order"]["qty"] or 0
        px = chk["order"]["price"] or 0
        if o["action"] == "sell_to_open":
            coll = k * 100 * qty if o["type"] == "put" else 0
            prem = px * 100 * qty
            intr = coll * rate / 100 * max(dte, 0) / 365
            base = coll if coll else (S or 0) * 100 * qty
            ret = (prem + intr) / base if base else 0
            out.update(interest_c=cents(intr), ret=ret, ann=ret * 365 / max(dte, 1))
            out["chances"] = self._chances(o["type"], S, k, px, dte, (q or {}).get("iv"), rate, (q or {}).get("iv_src"))
            if q and q.get("iv") and S and px:
                out["payoff"] = {"type": o["type"], "strike": k, "premium": px, "qty": qty, "S": S, "iv": q["iv"],
                                 "dte": dte, "rate": rate / 100, "covered": o["type"] == "call", "expiry": o["expiry"]}
        # strikes available (with a bid) for this expiry/type, and the expiration list
        try:
            c = self.quotes.chain(o["expiry"], symbol=o["symbol"])
            out["strikes"] = sorted({x["strike"] for x in c["rows"] if x["type"] == o["type"] and (x["bid"] or 0) > 0}
                                    | {k})
        except Exception:  # noqa: BLE001
            out["strikes"] = [k]
        try:
            out["groups"] = self._exp_groups(self.quotes.expirations(symbol=o["symbol"]))
        except Exception:  # noqa: BLE001
            out["groups"] = []
        if o["action"] == "sell_to_open":
            out["compare"] = self._compare(o, k, rate, S, order.get("compare") or "dates")
        return out

    def _compare(self, o, k, rate, S, mode):
        rows = []
        today = timeutil.today_ct()
        if mode == "dates":
            exps = [e for e in self.quotes.expirations(symbol=o["symbol"])
                    if dt.date.fromisoformat(e).weekday() in (3, 4)][:6]
            for e in exps:
                try:
                    q = self.quotes.quote(e, o["type"], k, fresh=False, symbol=o["symbol"])
                except Exception:  # noqa: BLE001
                    q = None
                d = (dt.date.fromisoformat(e) - today).days
                rows.append(self._cmp_row(q, o["type"], k, d, rate, S, exp=e, label=timeutil.fmt_exp(e)))
        else:
            try:
                c = self.quotes.chain(o["expiry"], symbol=o["symbol"])
            except Exception:  # noqa: BLE001
                return {"mode": mode, "rows": []}
            ks = sorted({x["strike"] for x in c["rows"] if x["type"] == o["type"] and (x["bid"] or 0) > 0})
            if k in ks:
                i = ks.index(k)
                near = ks[max(0, i - 2): i + 3]
            else:
                near = sorted(ks, key=lambda s: abs(s - k))[:5]
            d = (dt.date.fromisoformat(o["expiry"]) - today).days
            for s in sorted(near):
                q = next((x for x in c["rows"] if x["type"] == o["type"] and x["strike"] == s), None)
                rows.append(self._cmp_row(q, o["type"], s, d, rate, S, strike=s, label=strike_txt(s)))
        valid = [r for r in rows if r.get("ann") is not None]
        best = max(valid, key=lambda r: r["ann"]) if valid else None
        for r in rows:
            r["best"] = r is best
        return {"mode": mode, "rows": rows}

    def _cmp_row(self, q, typ, k, d, rate, S, **kw):
        if not q or not (q.get("bid") or 0) > 0:
            return {**kw, "dte": d, "bid": None, "ask": None, "fill": None, "ret": None, "ann": None,
                    "delta": q and q.get("delta")}
        f = q["mid"]
        coll = k * 100 if typ == "put" else 0
        base = coll or (S or 0) * 100
        ret = (f * 100 + coll * rate / 100 * max(d, 0) / 365) / base if base else 0
        return {**kw, "dte": d, "bid": q["bid"], "ask": q["ask"], "fill": f, "ret": ret,
                "ann": ret * 365 / max(d, 1), "delta": q.get("delta")}

    def api_review(self, order, shown=None):
        """Confirm step: re-quote, re-check, describe the trade. `shown` = the bid/ask the ticket displayed."""
        o = dict(order)
        err = self._trade_symbol(o)
        if err:
            return {"error": err}
        try:
            q = self._quote_for(o, fresh=True)
        except Exception as e:  # noqa: BLE001
            return {"error": f"Couldn't re-quote: {e}"}
        if q is None:
            return {"error": "No quote for this contract right now."}
        S = self.spot(o["symbol"])
        chk = self.led.check(o, q, S)
        moved = bool(shown) and (abs((shown.get("bid") or 0) - (q["bid"] or 0)) > 1e-9 or
                                 abs((shown.get("ask") or 0) - (q["ask"] or 0)) > 1e-9)
        too_old = self.quotes.is_too_old(q["asof"]) if q.get("asof") else False
        ok = chk["ok"] and not too_old
        msg = chk["msg"] if not too_old else "Quotes are more than 15 minutes old and couldn't be refreshed."
        no = chk["order"]
        if no["action"].endswith("shares"):
            title = f"{'BUY' if no['action'] == 'buy_shares' else 'SELL'} {no['qty']} {no['symbol']} SHARES"
        else:
            words = {"sell_to_open": "SELL TO OPEN", "buy_to_open": "BUY TO OPEN", "buy_to_close": "BUY TO CLOSE",
                     "sell_to_close": "SELL TO CLOSE"}[no["action"]]
            e = dt.date.fromisoformat(o["expiry"])
            title = f"{words} {no['qty']} × {o['symbol']} {e.strftime('%a %b %d %Y')} {strike_txt(float(o['strike']))} " \
                    f"{'Put' if o['type'] == 'put' else 'Call'}"
        pos = self.led.position(no["position_id"]) if no.get("position_id") else None
        return {"ok": ok, "msg": msg, "warn": chk["warn"], "effects": chk["effects"], "quote": q, "moved": moved,
                "stale": bool(q.get("stale")) or not self._market()["open"], "title": title, "order": no,
                "position": _pubpos(pos) if pos else None, "quote_txt": timeutil.fmt_ct(q["asof"], with_et=False)
                if q.get("asof") else ""}

    def api_place(self, order):
        o = dict(order)
        err = self._trade_symbol(o)
        if err:
            return {"error": err}
        try:
            q = self._quote_for(o, fresh=False)
            res = self.led.place(o, q, self.spot(o["symbol"]))
        except TradeError as e:
            return {"error": str(e)}
        except Exception as e:  # noqa: BLE001
            log.exception("place failed")
            return {"error": f"The trade wasn't placed: {e}"}
        extra = None
        if o.get("action") == "sell_to_open" and q:
            try:
                dte = (dt.date.fromisoformat(o["expiry"]) - timeutil.today_ct()).days
                ch = self._chances(o["type"], self.spot(o["symbol"]), float(o["strike"]), float(o["price"]), dte, q.get("iv"),
                                   self.rates.for_day(timeutil.today_ct()), q.get("iv_src"))
                extra = {"chances": ch} if ch else None
            except Exception:  # noqa: BLE001
                log.exception("chances at open")
        if o["symbol"] == SYMBOL:      # the saved readings are TQQQ's, so they aren't stamped on other symbols' trades
            self._stamp_readings(res.get("event_id"), extra)
        if o.get("action") == "buy_shares" and o["symbol"] != SYMBOL:
            # a symbol you hold is a symbol you track
            cur = watch.clean_list(self.settings.get("watchlist"))
            if o["symbol"] not in cur and len(cur) < watch.MAX:
                self.settings.update(watchlist=cur + [o["symbol"]])
                self._wl = None
        return {"ok": True, **res}

    def _stamp_readings(self, event_id, extra=None):
        """Save the current indicator readings (and, for opens, the chances) with a trade. Never blocks the trade;
        skipped if nothing is available."""
        if not event_id:
            return
        try:
            if self.ind.stale(ttl=30 * 60):
                self.ind.warm()
                self.ind.wait_warm(12)
            snap = self.ind.snapshot() or ({"asof": timeutil.iso()} if extra else None)
            if snap and extra:
                snap.update(extra)
            if snap:
                with self.db.tx():
                    self.db.x("INSERT OR REPLACE INTO trade_readings(event_id,asof,data) VALUES(?,?,?)",
                              (event_id, snap["asof"], json.dumps(snap)))
        except Exception:  # noqa: BLE001
            log.exception("couldn't save indicator readings")

    def _readings(self, event_id):
        r = self.db.one("SELECT data FROM trade_readings WHERE event_id=?", (event_id,))
        return json.loads(r[0]) if r else None

    def _position_readings(self, pid):
        """Readings saved on each trade of a position, oldest first."""
        out = []
        for e in self.db.q("SELECT e.id, e.ts, e.data, r.data FROM events e JOIN trade_readings r ON r.event_id=e.id "
                           "WHERE e.position_id=? ORDER BY e.ts, e.id", (pid,)):
            act = json.loads(e[2] or "{}").get("action", "")
            f = _fmt_ts(e[1])
            out.append({"when": f["d"], "day": f["day"], "label": ACTION_WORDS.get(act, "Trade"), **json.loads(e[3])})
        return out

    # ------------------------------------------------------------------ history badge
    def _read_through(self):
        return int(self.db.val("SELECT value FROM meta WHERE key='errors_read_through'") or 0)

    def api_mark_read(self):
        """Clear the History badge (errors up to now) and hide this session's startup-warning banner."""
        top = self.db.val("SELECT MAX(id) FROM events WHERE is_error=1 OR is_warning=1", default=0)
        with self.db.tx():
            self.db.x("INSERT OR REPLACE INTO meta(key,value) VALUES('errors_read_through',?)", (str(top),))
        self._warnings_read = True
        return {"ok": True}

    # ------------------------------------------------------------------ indicators
    def api_indicators(self, range="5Y", refresh=False, symbol=None):
        """Five years of everything; each chart group on the tab slices its own range. `symbol` (v1.18.0) is TQQQ or
        a tracked symbol: price and stochastics are that symbol's; implied volatility is TQQQ-only, and your trades are that symbol's own."""
        months = 60
        sym = watch.clean_symbol(symbol) or SYMBOL
        if sym != SYMBOL and sym not in watch.clean_list(self.settings.get("watchlist")):
            return {"error": f"{sym} isn't on your tracked list."}
        if refresh:
            self.ind.refresh(force=True)
        elif self.ind.stale():
            self.ind.wait_warm(20)
            if self.ind.stale():
                self.ind.refresh()
        src = "tqqq" if sym == SYMBOL else self.ind.refresh_symbol(sym, force=bool(refresh))
        v = self.ind.view(months, src)
        v["range"] = "5Y"
        v["symbol"] = sym
        v["symbols"] = [SYMBOL] + watch.clean_list(self.settings.get("watchlist"))
        v.update(self._vol_series(v["days"], v["close"], with_iv=sym == SYMBOL))
        v["trades"] = self._trade_days(v["days"][0] if v["days"] else None, sym)
        for st in v["status"].values():
            if st["at"]:
                st["at_txt"] = timeutil.fmt_ct(st["at"], with_date=True)
        v["market"] = self._market()
        return v

    # ------------------------------------------------------------------ volatility (v1.11.0)
    def _vol_series(self, days, closes, with_iv=True):
        """IV history (TQQQ 30-day ATM, saved daily since v1.9.0) and 30-day realized volatility, lined up with the
        Indicators days, plus today's IV with its rank and percentile over the past year of readings."""
        hist = dict(ivhist.history(self.db)) if with_iv else {}   # saved IV is TQQQ's only
        iv = [hist.get(d) for d in days]
        hv = [None] * len(days)
        rets = [math.log(closes[i] / closes[i - 1]) if closes[i] and closes[i - 1] else None for i in range(1, len(closes))]
        for i in range(30, len(closes)):
            w = [x for x in rets[i - 30:i] if x is not None]
            if len(w) >= 20:
                m = sum(w) / len(w)
                hv[i] = round(math.sqrt(sum((x - m) ** 2 for x in w) / (len(w) - 1)) * math.sqrt(252), 4)
        now = None
        if hist:
            last_day = max(hist)
            year = [v for d, v in hist.items() if d > (dt.date.fromisoformat(last_day) - dt.timedelta(days=365)).isoformat()]
            cur = hist[last_day]
            lo, hi = min(year), max(year)
            now = {"iv": cur, "day": last_day, "n": len(year), "lo": lo, "hi": hi,
                   "rank": round((cur - lo) / (hi - lo) * 100) if hi > lo else None,
                   "pct": round(sum(1 for v in year if v < cur) / len(year) * 100) if len(year) > 1 else None,
                   "hv": next((x for x in reversed(hv) if x is not None), None)}
        return {"iv": iv, "hv": hv, "ivnow": now}

    def _trade_days(self, since=None, symbol=SYMBOL):
        """This run's trades, assignments and expirations of `symbol` by day (CT), for the Indicators trade layer.
        An event's symbol is in its data (share trades), else its option's, else TQQQ (older events)."""
        r = self.led.run()
        if not r:
            return {}
        out = {}
        kinds = {"Trade": "trade", "Shares": "trade", "Assigned": "assign", "Called away": "assign", "Expired": "expire",
                 "Exercised": "assign"}
        for e in self.db.q("SELECT e.ts, e.kind, e.title, e.data, p.symbol FROM events e LEFT JOIN positions p "
                           "ON p.id=e.position_id WHERE e.run_id=? AND e.kind IN (%s) ORDER BY e.ts" %
                           ",".join("?" * len(kinds)), (r["id"], *kinds)):
            try:
                esym = json.loads(e[3] or "{}").get("symbol")
            except ValueError:
                esym = None
            if (esym or e[4] or SYMBOL) != symbol:
                continue
            day = timeutil.parse(e[0]).astimezone(timeutil.CT).date().isoformat()
            if since and day < since:
                continue
            k = kinds[e[1]]
            if k == "trade":
                k = "open" if e[2].lower().startswith(("sell to open", "buy to open", "buy ")) else "close"
            out.setdefault(day, []).append({"kind": k, "text": e[2]})
        return out

    def api_vol_now(self):
        """IV by expiration (term structure) and IV by strike for the expiration nearest 30 days (skew), from the
        chains. Fetches chains not already cached, so the tab asks for this after it has drawn."""
        S = self.price()
        if not S:
            return {"error": "No TQQQ price yet."}
        today = timeutil.today_ct()
        term, rows30, best = [], None, None
        try:
            exps = [e for e in self.quotes.expirations() if 2 <= (dt.date.fromisoformat(e) - today).days <= 130][:12]
        except Exception as e:  # noqa: BLE001
            return {"error": f"No expirations: {e}"}
        for e in exps:
            try:
                c = self.quotes.chain(e)
            except Exception:  # noqa: BLE001
                continue
            dte = (dt.date.fromisoformat(e) - today).days
            v = ivhist.atm_iv(c["rows"], S)
            if v:
                term.append({"expiry": e, "label": timeutil.fmt_exp(dt.date.fromisoformat(e)), "dte": dte, "iv": round(v, 4)})
            if best is None or abs(dte - 30) < abs(best - 30):
                best, rows30, exp30 = dte, c["rows"], e
        skew = []
        if rows30:
            for x in sorted(rows30, key=lambda r: r["strike"]):
                otm = (x["type"] == "put" and x["strike"] < S) or (x["type"] == "call" and x["strike"] >= S)
                if otm and x.get("iv") and 0.6 * S <= x["strike"] <= 1.4 * S and (x.get("bid") or 0) > 0:
                    skew.append({"strike": x["strike"], "iv": round(x["iv"], 4), "type": x["type"]})
        return {"price": S, "term": term, "skew": skew,
                "skew_expiry": rows30 and timeutil.fmt_exp(dt.date.fromisoformat(exp30)), "skew_dte": best}

    # ------------------------------------------------------------------ position panel
    def api_position(self, id):
        p = self.led.position(int(id))
        if not p:
            return {"error": "Position not found."}
        if p["status"] != "open":
            return self._position_story(p)
        S = self.spot(p["symbol"])
        q = None
        try:
            q = self.quotes.quote(p["expiry"], p["type"], p["strike"], fresh=False, symbol=p["symbol"])
        except Exception:  # noqa: BLE001
            pass
        rate = self.rates.for_day(timeutil.today_ct()) or 0
        dte = (dt.date.fromisoformat(p["expiry"]) - timeutil.today_ct()).days
        coll = p["collateral_c"]
        sign = 1 if p["side"] == "short" else -1
        pnl = cents((p["open_price"] - q["mid"]) * 100 * p["open_qty"]) * sign if q else None
        prem = cents(p["open_price"]) * 100 * p["open_qty"]
        ch_now = ch_open = ret = ann = days = None
        if p["side"] == "short":
            ch_now = self._chances(p["type"], S, p["strike"], p["open_price"], dte, (q or {}).get("iv"), rate, (q or {}).get("iv_src"))
            first = self.db.one("SELECT r.data FROM events e JOIN trade_readings r ON r.event_id=e.id WHERE "
                                "e.position_id=? AND e.kind='Trade' ORDER BY e.ts, e.id LIMIT 1", (p["id"],))
            ch_open = json.loads(first[0]).get("chances") if first else None
            prem_d = p["open_price"] * 100 * p["open_qty"]
            base = coll / 100 if p["type"] == "put" else (S or 0) * 100 * p["open_qty"]
            held = (timeutil.today_ct() - timeutil.parse(p["opened_at"]).astimezone(timeutil.CT).date()).days
            days = max(held + max(dte, 0), 1)
            if base:
                ret = (prem_d + intr_full(coll, rate, days)) / base if p["type"] == "put" else prem_d / base
                ann = ret * 365 / days
        return {**_pubpos(p), "readings": self._position_readings(p["id"]), "chances": ch_now, "chances_open": ch_open,
                "ret": ret, "ann": ann, "days_total": days, "quote": q, "pnl_c": pnl, "pnl_pct": pnl / prem if (pnl is not None and prem) else None,
                "premium_c": prem, "interest_c": cents(coll / 100 * rate / 100 * max(dte, 0) / 365), "dte": dte,
                "price": S, "dist": (S - p["strike"]) / p["strike"] if S else None,
                "otm": (S > p["strike"]) if p["type"] == "put" else (S < p["strike"])}

    def _position_story(self, p):
        """A finished position: what happened, start to end, with every History event for it."""
        evs = []
        close_notes = []
        bought_back = []
        for e in self.db.q("SELECT * FROM events WHERE position_id=? ORDER BY ts, id", (p["id"],)):
            data = json.loads(e["data"] or "{}")
            if data.get("close_note"):
                close_notes.append(data["close_note"])
            if data.get("action") in ("buy_to_close", "sell_to_close"):
                bought_back.append((data.get("qty"), data.get("price")))
            f = _fmt_ts(e["ts"])
            evs.append({"id": e["id"], "when": timeutil.fmt_date(f["day"]), "kind": e["kind"], "title": e["title"],
                        "detail": e["detail"]})
        opened = timeutil.parse(p["opened_at"]).astimezone(timeutil.CT).date()
        ended = timeutil.parse(p["closed_at"]).astimezone(timeutil.CT).date() if p["closed_at"] else None
        outcome = {"closed": "Closed early" if p["side"] == "short" else "Sold before expiration", "expired":
                   "Expired worthless", "assigned": "Assigned", "called": "Called away",
                   "exercised": "Exercised"}.get(p["status"], p["status"].title())
        settle = next((e for e in self.db.q("SELECT data FROM events WHERE position_id=? AND kind IN "
                                            "('Expired','Assigned','Called away','Exercised')", (p["id"],))), None)
        close_px = json.loads(settle[0]).get("close") if settle else None
        return {**_pubpos(p), "readings": self._position_readings(p["id"]), "finished": True, "outcome": outcome, "events": evs, "close_notes": close_notes,
                "bought_back": bought_back, "premium_c": cents(p["open_price"]) * 100 * p["qty"],
                "result_c": p["realized_c"], "interest_c": cents(self.led.interest_on_collateral(p)),
                "opened_day": timeutil.fmt_date(opened), "ended_day": ended and timeutil.fmt_date(ended),
                "days_held": (ended - opened).days if ended else None, "settle_close": close_px}

    # ------------------------------------------------------------------ history
    def api_history(self, filter="All", tag=None, day=None):
        r = self.led.run()
        rid = r["id"] if r else -1
        rows = self.db.q("SELECT * FROM events WHERE (run_id=? OR run_id IS NULL) ORDER BY ts DESC, id DESC", (rid,))
        cats = {"Trades": ("Trade", "Shares", "Summary"), "Expirations & Assignments":
                ("Expired", "Assigned", "Called away", "Exercised"), "Interest": ("Interest", "Dividend")}
        out = []
        for e in rows:
            tags = [t[0] for t in self.db.q("SELECT tag FROM event_tags WHERE event_id=? ORDER BY tag", (e["id"],))]
            if filter == "Errors" and not (e["is_error"] or e["is_warning"]):
                continue
            if filter in cats and e["kind"] not in cats[filter]:
                continue
            if tag and tag not in tags:
                continue
            f = _fmt_ts(e["ts"])
            if day and f["day"] != day:
                continue
            out.append({"id": e["id"], **f, "kind": e["kind"], "title": e["title"], "detail": e["detail"], "tags": tags,
                        "err": bool(e["is_error"]), "warn": bool(e["is_warning"]), "data": json.loads(e["data"] or "{}"),
                        "lot_id": e["lot_id"], "position_id": e["position_id"], "readings": self._readings(e["id"]),
                        "share_event": e["kind"] in ("Assigned", "Called away", "Shares", "Exercised") and e["lot_id"]})
        total = self.db.val("SELECT COUNT(*) FROM events WHERE run_id=? OR run_id IS NULL", (rid,), 0)
        return {"events": out, "total": total, "tags": self._all_tags()}

    # ------------------------------------------------------------------ calendar
    TRADE_KINDS = ("Trade", "Shares")

    def _closes(self, start, end):
        """TQQQ daily closes {iso: close} for [start, end], fetching any missing past days from the provider once."""
        rows = {r[0]: r[1] for r in self.db.q("SELECT day, close FROM prices WHERE symbol=? AND day>=? AND day<=?",
                                              (SYMBOL, start.isoformat(), end.isoformat()))}
        want = [d for d in _days(start, end) if marketcal.is_trading_day(d) and d.isoformat() not in rows]
        if want:
            try:
                got = self.provider.daily_closes(min(want), max(want))
                with self.db.tx():
                    for d, c in got.items():
                        self.db.x("INSERT OR REPLACE INTO prices(symbol,day,close) VALUES(?,?,?)", (SYMBOL, d, c))
                rows.update(got)
            except Exception as e:  # noqa: BLE001
                log.warning("calendar closes: %s", e)
        return rows

    def api_calendar(self, month=None):
        today = timeutil.today_ct()
        y, m = (map(int, month.split("-")) if month else (today.year, today.month))
        first = dt.date(y, m, 1)
        last = dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
        grid_start = first - dt.timedelta(days=first.weekday())
        grid_end = last + dt.timedelta(days=4 - last.weekday()) if last.weekday() < 5 else last
        now = timeutil.now()
        closed_through = marketcal.last_close_dt(now).astimezone(timeutil.ET).date()
        prev_day = marketcal.prev_trading_day(grid_start)
        closes = self._closes(prev_day, min(grid_end, closed_through)) if prev_day <= closed_through else {}
        r = self.led.run()
        rid = r["id"] if r else -1
        days = {}
        for d in _days(grid_start, grid_end):
            if d.weekday() >= 5:
                continue
            iso = d.isoformat()
            cell = {"day": iso, "n": d.day, "in_month": d.month == m, "today": d == today, "items": []}
            hol = marketcal.holiday_name(d)
            if hol:
                cell["holiday"] = hol
            elif d in marketcal.early_closes(d.year):
                cell["early"] = f"Early close 12:00 PM CT · {marketcal.early_closes(d.year)[d]}"
            if d <= closed_through and iso in closes:
                pd = marketcal.prev_trading_day(d)
                pc = closes.get(pd.isoformat())
                cell["close"] = closes[iso]
                cell["chg"] = (closes[iso] / pc - 1) if pc else None
            days[iso] = cell
        # expiries
        if r:
            for p in self.db.q("SELECT id FROM positions WHERE run_id=? AND expiry>=? AND expiry<=? ORDER BY strike",
                               (rid, grid_start.isoformat(), grid_end.isoformat())):
                pos = self.led.position(p[0])
                c = days.get(pos["expiry"])
                if not c:
                    continue
                short = f"{strike_txt(pos['strike'])} {'Put' if pos['type'] == 'put' else 'Call'}"
                if pos["status"] == "open":
                    c["items"].append({"kind": "expiry", "active": True, "text": f"{short} ×{pos['open_qty']}",
                                       "tip": f"{pos['label']} · {pos['open_qty']} open · double-click: open in the Chain",
                                       "go": f"chainpos:{pos['id']}", "side": pos["side"]})
                elif pos["status"] in ("expired", "assigned", "called", "exercised"):
                    ev = self.db.one("SELECT id FROM events WHERE position_id=? AND kind IN "
                                     "('Expired','Assigned','Called away','Exercised') ORDER BY id LIMIT 1", (pos["id"],))
                    word = {"expired": "expired", "assigned": "assigned", "called": "called away",
                            "exercised": "exercised"}[pos["status"]]
                    c["items"].append({"kind": "expiry", "active": False, "text": f"{short} ×{pos['qty']} · {word}",
                                       "tip": f"{pos['label']} · {word} · double-click: open in History",
                                       "go": f"history:event:{ev[0]}" if ev else "history"})
        # interest pay dates
        for pdate in marketcal.pay_dates_between(grid_start - dt.timedelta(days=1), grid_end):
            c = days.get(pdate.isoformat())
            if not c:
                continue
            ev = self.db.one("SELECT id, title FROM events WHERE run_id=? AND kind='Interest' AND substr(ts,1,10)>=? "
                             "AND substr(ts,1,10)<=? ORDER BY id DESC LIMIT 1",
                             (rid, (pdate - dt.timedelta(days=1)).isoformat(), (pdate + dt.timedelta(days=1)).isoformat()))
            amt = self.db.val("SELECT SUM(amount_c) FROM cash WHERE run_id=? AND reason='interest' AND day=?",
                              (rid, pdate.isoformat()), 0) if r else 0
            if amt:
                c["items"].append({"kind": "interest", "active": True, "text": f"Interest {money(amt, True)}",
                                   "tip": "Interest posted · double-click: open in History",
                                   "go": f"history:event:{ev['id']}" if ev else "history"})
            elif r and pdate >= today:
                c["items"].append({"kind": "interest", "active": True, "text": "Interest pay day",
                                   "tip": f"Accrued interest is paid today ({money(cents(self.led.accrued()))} accrued so far)"})
        # market events (built-in schedule) and TQQQ ex-dividend dates (Yahoo)
        for ev in events.events_between(grid_start, grid_end):
            c = days.get(ev["day"].isoformat())
            if c:
                c.setdefault("events", []).append({"kind": ev["kind"], "text": ev["short"], "tip": ev["name"]})
        earn = {}
        for sym, day in self.db.q("SELECT symbol, day FROM earnings WHERE day>=? AND day<=? ORDER BY symbol",
                                  (grid_start.isoformat(), grid_end.isoformat())):
            earn.setdefault(day, []).append(sym)
        for day, syms in earn.items():
            c = days.get(day)
            if c:
                c.setdefault("events", []).append({
                    "kind": "earn", "text": " · ".join(syms) + " earnings",
                    "tip": f"{', '.join(syms)} report{'s' if len(syms) == 1 else ''} earnings (date from Yahoo; "
                           "usually before the open or after the close). Big Nasdaq weights: can move TQQQ overnight."})
        for exd, amt in self._ex_dividends():
            c = days.get(exd.isoformat())
            if c:
                c.setdefault("events", []).append({
                    "kind": "exdiv", "text": f"Ex-div ${amt:.4f}".rstrip("0") if amt else "Ex-dividend",
                    "tip": f"{SYMBOL} ex-dividend date" + (f" · ${amt:.4f} per share" if amt else "")
                    + " · in-the-money covered calls are more likely to be assigned early the day before"})
        # your notes, events and reminders (v1.12.0)
        for n in self.db.q("SELECT * FROM notes WHERE deleted=0 AND day>=? AND day<=? ORDER BY time IS NOT NULL, time, id",
                           (grid_start.isoformat(), grid_end.isoformat())):
            c = days.get(n["day"])
            if c:
                c.setdefault("notes", []).append({"id": n["id"], "kind": n["kind"], "title": n["title"], "body": n["body"],
                                                  "time": n["time"], "time_txt": n["time"] and _hm(n["time"]),
                                                  "remind": n["remind"]})
        # trade days
        if r:
            for row in self.db.q("SELECT ts, kind FROM events WHERE run_id=? AND kind IN ('Trade','Shares')", (rid,)):
                iso = _fmt_ts(row["ts"])["day"]
                c = days.get(iso)
                if c:
                    c["trades"] = c.get("trades", 0) + 1
        weeks = []
        wk = []
        for iso in sorted(days):
            wk.append(days[iso])
            if len(wk) == 5:
                weeks.append(wk)
                wk = []
        start_m = dt.date.fromisoformat(r["start_day"]).strftime("%Y-%m") if r else None
        beyond = grid_end > events.COVERED_THROUGH
        return {"month": f"{y:04d}-{m:02d}", "label": first.strftime("%B %Y"), "weeks": weeks,
                "prev": (first - dt.timedelta(days=1)).strftime("%Y-%m"), "next": (last + dt.timedelta(days=1)).strftime("%Y-%m"),
                "this_month": today.strftime("%Y-%m"), "run_start_month": start_m,
                "events_note": f"Fed, CPI and jobs dates are built in through {events.COVERED_THROUGH.strftime('%B %Y')}; "
                               "later ones arrive with an app update." if beyond else None}

    EARNINGS = ("NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "AVGO", "TSLA")

    def _earnings_refresh(self):
        """Fetch upcoming earnings dates for the Nasdaq heavyweights, at most once a day (in the background)."""
        today = timeutil.today_ct().isoformat()
        if self.db.val("SELECT value FROM meta WHERE key='earnings_checked'") == today:
            return
        if getattr(self, "_earn_thread", None) and self._earn_thread.is_alive():
            return

        def run():
            try:
                got = self.provider.earnings_dates(self.EARNINGS)
                with self.db.tx():
                    for sym, ds in got.items():
                        # an upcoming date can move: replace this symbol's future dates with the new ones
                        self.db.x("DELETE FROM earnings WHERE symbol=? AND day>=?", (sym, today))
                        for d in ds:
                            self.db.x("INSERT OR IGNORE INTO earnings(symbol,day) VALUES(?,?)", (sym, d.isoformat()))
                    self.db.x("INSERT OR REPLACE INTO meta(key,value) VALUES('earnings_checked',?)", (today,))
            except Exception as e:  # noqa: BLE001
                log.warning("earnings dates: %s", e)
        self._earn_thread = threading.Thread(target=run, daemon=True, name="earnings")
        self._earn_thread.start()

    # ------------------------------------------------------------------ Market tab (v1.12.0)
    MARKET_TTL = 180

    def _earnings_history_refresh(self):
        """Past earnings dates for the heavyweights (for the earnings-impact table), at most once a week."""
        today = timeutil.today_ct()
        last = self.db.val("SELECT value FROM meta WHERE key='earnings_hist_checked'")
        if last and (today - dt.date.fromisoformat(last)).days < 7:
            return
        if getattr(self, "_earnh_thread", None) and self._earnh_thread.is_alive():
            return

        def run():
            try:
                got = self.provider.earnings_history(self.EARNINGS)
                with self.db.tx():
                    for sym, ds in got.items():
                        for d in ds:
                            if d < today:
                                self.db.x("INSERT OR IGNORE INTO earnings(symbol,day) VALUES(?,?)", (sym, d.isoformat()))
                    self.db.x("INSERT OR REPLACE INTO meta(key,value) VALUES('earnings_hist_checked',?)", (today.isoformat(),))
            except Exception as e:  # noqa: BLE001
                log.warning("earnings history: %s", e)
        self._earnh_thread = threading.Thread(target=run, daemon=True, name="earnings-history")
        self._earnh_thread.start()

    def _earnings_impact(self):
        """For each heavyweight: TQQQ's move around its last 8 reports, from the close before the report date to
        the close the trading day after (two sessions, so it covers before-the-open and after-the-close reports)."""
        if not (self.ind.data.get("tqqq") or {}).get("value"):
            self.ind.warm()
            self.ind.wait_warm(15)
        bars = (self.ind.data.get("tqqq") or {}).get("value") or []
        closes = {b["day"]: b["close"] for b in bars}
        today = timeutil.today_ct()
        out = []
        for sym in self.EARNINGS:
            ds = [dt.date.fromisoformat(r[0]) for r in self.db.q("SELECT day FROM earnings WHERE symbol=? ORDER BY day", (sym,))]
            nxt = next((d for d in ds if d >= today), None)
            est = False
            past = [d for d in ds if d < today]
            if nxt is None and past:
                # no date announced yet (usual right after a report): estimate one quarter after the last report
                est, nxt = True, past[-1]
                while nxt < today:
                    nxt += dt.timedelta(days=91)
                while not marketcal.is_trading_day(nxt):
                    nxt += dt.timedelta(days=1)
            moves = []
            for d in [d for d in ds if d < today]:
                before = closes.get(marketcal.prev_trading_day(d).isoformat())
                after = closes.get(marketcal.next_trading_day(d).isoformat())
                if before and after and marketcal.next_trading_day(d) < today:
                    moves.append({"day": d.isoformat(), "label": timeutil.fmt_date(d.isoformat()), "move": round(after / before - 1, 4)})
            moves = moves[-8:]
            ab = [abs(m["move"]) for m in moves]
            out.append({"symbol": sym, "next": nxt and nxt.isoformat(), "next_txt": nxt and timeutil.fmt_date(nxt.isoformat()),
                        "days_to": nxt and (nxt - today).days, "est": est, "moves": moves,
                        "avg_abs": round(sum(ab) / len(ab), 4) if ab else None,
                        "worst": min((m["move"] for m in moves), default=None), "best": max((m["move"] for m in moves), default=None)})
        # nearest report first (estimated dates included); no date at all goes last
        out.sort(key=lambda x: (x["next"] is None, x["next"] or "", x["symbol"]))
        return out

    def api_market(self, refresh=False):
        """The Market tab: QQQ and TQQQ today, the Nasdaq heavyweights as a heat map, what's coming up, and how
        TQQQ has moved around each heavyweight's past earnings."""
        self._earnings_refresh()
        self._earnings_history_refresh()
        syms = ("QQQ", SYMBOL) + self.EARNINGS
        c = getattr(self, "_mkt", None)
        err = None
        if refresh or not c or time.time() - c["t"] > self.MARKET_TTL:
            try:
                snap = self.provider.market_snapshot(syms)
                if snap:
                    c = self._mkt = {"t": time.time(), "snap": snap, "asof": timeutil.iso()}
            except Exception as e:  # noqa: BLE001
                err = f"Couldn't get market quotes: {e}"
        snap = (c or {}).get("snap") or {}
        nexte = {r[0]: r[1] for r in self.db.q("SELECT symbol, MIN(day) FROM earnings WHERE day>=? GROUP BY symbol",
                                               (timeutil.today_ct().isoformat(),))}

        def row(s):
            q = snap.get(s)
            if not q:
                return {"symbol": s, "missing": True}
            chg = q["price"] / q["prev_close"] - 1 if q.get("prev_close") else None
            return {"symbol": s, "price": q["price"], "prev": q.get("prev_close"), "chg": chg, "cap": q.get("market_cap"),
                    "next_earn": nexte.get(s) and timeutil.fmt_date(nexte[s])}
        today = timeutil.today_ct()
        soon = []
        for ev in events.events_between(today, today + dt.timedelta(days=7)):
            soon.append({"day": ev["day"].isoformat(), "day_txt": timeutil.fmt_date(ev["day"].isoformat()), "text": ev["name"], "kind": ev["kind"]})
        for s, d in sorted(nexte.items(), key=lambda x: x[1]):
            if d <= (today + dt.timedelta(days=7)).isoformat():
                soon.append({"day": d, "day_txt": timeutil.fmt_date(d), "text": f"{s} earnings", "kind": "earn"})
        soon.sort(key=lambda x: x["day"])
        return {"qqq": row("QQQ"), "tqqq": row(SYMBOL), "heavy": [row(s) for s in self.EARNINGS], "soon": soon,
                "earnings": self._earnings_impact(), "error": err,
                "asof": c and timeutil.fmt_ct(timeutil.parse(c["asof"]), with_date=True), "market": self._market()}

    # ------------------------------------------------------------------ tracked symbols (v1.14.0)
    WATCH_TTL = 60

    def _watch_snap(self, syms, refresh=False):
        """{symbol: {price, prev_close}} for the tracked list, cached for a minute; failures keep the last good copy."""
        c = getattr(self, "_wl", None)
        if c and not refresh and c["syms"] == list(syms) and time.time() - c["t"] < self.WATCH_TTL:
            return c["snap"], None
        try:
            snap = self.provider.market_snapshot(list(syms)) or {}
        except Exception as e:  # noqa: BLE001
            return (c or {}).get("snap") or {}, f"Couldn't get quotes: {e}"
        snap = {**((c or {}).get("snap") or {}), **snap}
        self._wl = {"t": time.time(), "syms": list(syms), "snap": snap, "asof": timeutil.iso()}
        return snap, None

    def api_watchlist(self, refresh=False):
        """The tracked symbols with price and today's change. Indexes are tracked only; they can't be bought."""
        syms = watch.clean_list(self.settings.get("watchlist"))
        snap, err = self._watch_snap(syms, refresh)
        rows = []
        for s in syms:
            q = snap.get(s)
            row = {"symbol": s, "name": watch.NAMES.get(s, ""), "index": watch.is_index(s)}
            if q and q.get("price"):
                row.update(price=q["price"], prev=q.get("prev_close"),
                           chg=q["price"] / q["prev_close"] - 1 if q.get("prev_close") else None)
            else:
                row["missing"] = True
            rows.append(row)
        c = getattr(self, "_wl", None)
        return {"rows": rows, "error": err, "max": watch.MAX,
                "asof": c and timeutil.fmt_ct(timeutil.parse(c["asof"]), with_date=True)}

    CHART_TTL = 15 * 60

    def api_watch_charts(self, refresh=False):
        """A year of daily closes for each tracked symbol, for the watchlist's small charts. Symbols are fetched side by
        side and cached for 15 minutes; one that fails is left out (and retried next time), not an error for the rest."""
        from concurrent.futures import ThreadPoolExecutor
        syms = watch.clean_list(self.settings.get("watchlist"))
        cache = self.__dict__.setdefault("_wc", {})
        today = timeutil.today_ct()
        start = today - dt.timedelta(days=370)
        todo = [s for s in syms if refresh or s not in cache or time.time() - cache[s][0] > self.CHART_TTL]

        def get(s):
            try:
                cl = self.provider.daily_closes(start, today, symbol=s)
                return s, sorted(cl.items()) if cl else None
            except Exception as e:  # noqa: BLE001
                log.warning("watch chart %s: %s", s, e)
                return s, None
        if todo:
            with ThreadPoolExecutor(max_workers=6) as ex:
                for s, rows in ex.map(get, todo):
                    if rows:
                        cache[s] = (time.time(), rows)
        return {"series": {s: [[d, c] for d, c in cache[s][1]] for s in syms if s in cache},
                "missing": [s for s in syms if s not in cache]}

    def api_watch_add(self, symbol=""):
        """Add a symbol after Yahoo returns a price for it, so a typo can't sit in the list."""
        s = watch.clean_symbol(symbol)
        if not s:
            return {"error": "That doesn't look like a ticker. Use letters, like QQQ, BRK-B, or ^VIX for an index."}
        cur = watch.clean_list(self.settings.get("watchlist"))
        if s in cur:
            return {"error": f"{s} is already on the list."}
        if s == SYMBOL:
            return {"error": f"{SYMBOL} is already tracked everywhere in Ghost Trader."}
        if len(cur) >= watch.MAX:
            return {"error": f"The list holds up to {watch.MAX} symbols. Remove one first."}
        try:
            got = self.provider.market_snapshot([s]) or {}
        except Exception as e:  # noqa: BLE001
            return {"error": f"Couldn't check {s} with Yahoo: {e}"}
        if not (got.get(s) or {}).get("price"):
            return {"error": f"Yahoo has no quote for {s}. Check the spelling (indexes start with ^)."}
        self.settings.update(watchlist=cur + [s])
        self._wl = None
        return {"ok": True, "symbol": s}

    def api_watch_remove(self, symbol=""):
        s = watch.clean_symbol(symbol)
        cur = watch.clean_list(self.settings.get("watchlist"))
        if s not in cur:
            return {"error": "That symbol isn't on the list."}
        self.settings.update(watchlist=[x for x in cur if x != s])
        self._wl = None
        return {"ok": True}

    # ------------------------------------------------------------------ calendar notes (v1.12.0)
    NOTE_REMIND = {"none": "no reminder", "morning": "reminder that morning (7:45 AM CT)",
                   "daybefore": "reminder the afternoon before (3:30 PM CT)",
                   "attime": "reminder at its time (when the app is open, else the next time it opens)"}

    def api_note_save(self, day, kind="note", title="", body="", time=None, remind="none", id=None):
        try:
            d = dt.date.fromisoformat(str(day))
        except ValueError:
            return {"error": "Pick a day."}
        title, body = (title or "").strip(), (body or "").strip()
        if kind not in ("note", "event"):
            return {"error": "A calendar item is a note or an event."}
        if not title:
            return {"error": "Write something first." if kind == "note" else "Give the event a title."}
        if len(title) > 200 or len(body) > 2000:
            return {"error": "That's too long for a calendar item."}
        if remind not in self.NOTE_REMIND:
            return {"error": "Unknown reminder."}
        tm = None
        if remind == "attime" and not time:
            return {"error": "Give it a time (like 1:15 PM) for a reminder at that time."}
        if time:
            try:
                tm = dt.datetime.strptime(str(time).strip().upper().replace(" ", ""), "%I:%M%p").strftime("%H:%M")
            except ValueError:
                try:
                    tm = dt.datetime.strptime(str(time).strip(), "%H:%M").strftime("%H:%M")
                except ValueError:
                    return {"error": "Times look like 2:30 PM or 14:30."}
        if remind == "attime":
            due = dt.datetime.combine(d, dt.datetime.strptime(tm, "%H:%M").time(), tzinfo=timeutil.CT)
            old_same = id and self.db.one("SELECT 1 FROM notes WHERE id=? AND deleted=0 AND day=? AND time=? AND remind='attime'",
                                          (int(id), d.isoformat(), tm))
            if due <= timeutil.now() and not old_same:
                return {"error": "That time has already passed."}
        now = timeutil.iso()
        word = "Note" if kind == "note" else "Event"
        when = timeutil.fmt_date(d.isoformat()) + (f", {_hm(tm)} CT" if tm else "")
        detail = " · ".join(x for x in [body, self.NOTE_REMIND[remind] if remind != "none" else ""] if x)
        if id:
            old = self.db.one("SELECT * FROM notes WHERE id=? AND deleted=0", (int(id),))
            if not old:
                return {"error": "That calendar item is gone."}
            self.db.x("UPDATE notes SET day=?, kind=?, title=?, body=?, time=?, remind=?, updated_at=?, "
                      "reminded_at=CASE WHEN day=? AND remind=? AND IFNULL(time,'')=? THEN reminded_at ELSE NULL END WHERE id=?",
                      (d.isoformat(), kind, title, body, tm, remind, now, d.isoformat(), remind, tm or "", int(id)))
            self.led.event("Note", f"{word} edited for {when}: {title}", detail, data={"note_id": int(id)})
            nid = int(id)
        else:
            nid = self.db.x("INSERT INTO notes(day, kind, title, body, time, remind, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                            (d.isoformat(), kind, title, body, tm, remind, now, now))
            self.led.event("Note", f"{word} added for {when}: {title}", detail, data={"note_id": nid})
        return {"ok": True, "id": nid}

    def api_reminders_due(self):
        """Exact-time reminders (v1.12.4): called by the open app every half minute and once at startup. Anything due
        and not yet sent is sent now (desktop notification) and returned for an in-app banner; items due while the
        app was closed come back marked `missed`, with when they were due. Each fires once."""
        items = notify.attime_due(self.led)
        return {"items": items}

    def api_note_delete(self, id):
        n = self.db.one("SELECT * FROM notes WHERE id=? AND deleted=0", (int(id),))
        if not n:
            return {"error": "That calendar item is gone."}
        self.db.x("UPDATE notes SET deleted=1, updated_at=? WHERE id=?", (timeutil.iso(), int(id)))
        word = "Note" if n["kind"] == "note" else "Event"
        self.led.event("Note", f"{word} deleted for {timeutil.fmt_date(n['day'])}: {n['title']}", "", data={"note_id": int(id)})
        return {"ok": True}

    def _ex_dividends(self):
        """[(date, amount)] past ex-dates from Yahoo plus the next announced one; fetched once per session."""
        if getattr(self, "_exdivs", None) is None:
            out = []
            try:
                out = [(d, a) for d, a in self.provider.dividends()]
                nxt = self.provider.next_ex_dividend()
                if nxt and all(d != nxt for d, _ in out):
                    out.append((nxt, None))
            except Exception as e:  # noqa: BLE001
                log.warning("ex-dividend dates: %s", e)
            self._exdivs = out
        return self._exdivs

    def api_history_csv(self):
        r = self.led.run()
        if not r:
            return {"error": "No run yet."}
        name = f"ghost-trader-history_{timeutil.today_ct().isoformat()}.csv"
        return self._save_text(name, csvout.history_csv(self.led, r["id"]))

    def api_lot(self, id):
        s = perf.lot_story(self.led, int(id), self.price())
        if not s:
            return {"error": "Lot not found."}
        for t in s["timeline"]:
            t["when"] = timeutil.fmt_date(timeutil.parse(t["ts"]).astimezone(timeutil.CT).date())
        s["lot"]["acquired"] = timeutil.fmt_date(s["lot"]["acquired_day"])
        return s

    # ------------------------------------------------------------------ performance
    def api_performance(self):
        p = perf.build(self.led, self.rates, self.price())
        if not p:
            return {"empty": True}
        p["labels"] = [timeutil.fmt_date(d) for d in p["days"]]
        for m in p["markers"]:
            m["when"] = timeutil.fmt_date(m["day"])
            m["story"] = perf.lot_story(self.led, m["lot_id"], self.price())
        for m in p["monthly"]:
            y, mo = map(int, m["month"].split("-"))
            m["label"] = dt.date(y, mo, 1).strftime("%b %Y")
        p["next_pay"] = timeutil.fmt_exp(marketcal.next_pay_date(timeutil.today_ct() - dt.timedelta(days=1)))
        return p

    def api_wheel(self):
        """Wheel cycles (v1.13.0): open ones for Portfolio, closed ones for Performance, plus the quick summary and
        the performance stats."""
        cs = wheel.cycles(self.led, self.price())
        return {"open": [c for c in cs if c["open"]], "closed": [c for c in reversed(cs) if not c["open"]],
                "summary": wheel.summary(cs), "stats": wheel.stats(self.led)}

    # ------------------------------------------------------------------ settings & tags
    def api_settings(self):
        rate, day, src = self.rates.latest()
        r = self.led.run()
        past = [{"id": x["id"], "start": timeutil.fmt_date(x["start_day"]), "end": timeutil.fmt_date(x["end_day"]),
                 "final_c": x["final_value_c"], "start_c": x["start_cash_c"], "name": x["csv_name"]}
                for x in self.db.q("SELECT * FROM runs WHERE closed_at IS NOT NULL ORDER BY id DESC")]
        backups = sorted((config.data_dir() / "backups").glob("ledger-*.db"))
        last_b = None
        if backups:
            last_b = timeutil.fmt_ct(dt.datetime.fromtimestamp(backups[-1].stat().st_mtime, dt.timezone.utc), with_date=True)
        return {"settings": self.settings.all(), "rate": {"rate": rate, "day": day and timeutil.fmt_date(day), "source": src},
                "run": r and {"start": dt.date.fromisoformat(r["start_day"]).strftime("%b %-d, %Y"),
                              "cash_c": r["start_cash_c"]},
                "past": past, "data_dir": str(config.data_dir()), "last_backup": last_b, "version": __version__,
                "tags": self._tag_counts(), "provider": self.provider.name, "demo": self.demo,
                "nudges": notify.status(), "install": config.install_kind(),
                "alerts": {"metrics": alerts.METRICS, "presets": alerts.PRESETS,
                           "rules": alerts.clean_rules(self.settings.get("ind_alerts")), "now": self.ind.snapshot()}}

    def api_test_notify(self, kind="expiry"):
        if kind == "eod":
            m = notify.eod_summary(self.led, self.price(), timeutil.today_ct(), self.rates.for_day(timeutil.today_ct()))
            if not m:
                return {"ok": False, "msg": "Start a run first."}
            ok, msg = notify.send(*m)
            return {"ok": ok, "msg": msg}
        ok, msg = notify.send("Ghost Trader", "Test notification: expiration-day reminders will look like this.")
        return {"ok": ok, "msg": msg}

    def api_settings_set(self, **kw):
        old = self.settings.all()
        if "manual_rate" in kw and kw["manual_rate"] not in (None, ""):
            kw["manual_rate"] = float(str(kw["manual_rate"]).replace("%", ""))
        elif "manual_rate" in kw:
            kw["manual_rate"] = None
        if "haircut" in kw:
            kw["haircut"] = float(str(kw["haircut"] or 0).replace("%", ""))
        if "long_options" in kw:
            kw["long_options"] = bool(kw["long_options"])
        if "ind_alerts" in kw:
            kw["ind_alerts"] = alerts.clean_rules(kw["ind_alerts"])
        if "auto_refresh" in kw:
            v = int(kw["auto_refresh"] or 0)
            if v not in (0, 5, 10, 15):
                return {"error": "Auto-refresh can be off, 5, 10 or 15 minutes."}
            kw["auto_refresh"] = v
        RANGES = ("14D", "1M", "3M", "6M", "1Y", "5Y")
        if "ind_ranges" in kw:
            cur = dict(self.settings.get("ind_ranges") or {})
            for g, v in (kw["ind_ranges"] or {}).items():
                if g in ("px", "st", "mood", "vol") and v in RANGES:
                    cur[g] = v
            kw["ind_ranges"] = cur
        if "out_range" in kw and kw["out_range"] not in RANGES:
            return {"error": "Unknown range."}
        if "eod_summary" in kw:
            kw["eod_summary"] = bool(kw["eod_summary"])
        if "ind_trades" in kw:
            kw["ind_trades"] = bool(kw["ind_trades"])
        self.settings.update(**kw)
        changed = [k for k in kw if old.get(k) != self.settings.get(k) and k not in ("chain_exp", "chain_view", "chain_symbol", "theme", "ind_ranges", "out_range", "ind_trades")]
        if changed and self.led.run():
            nice = {"av_key": "Alpha Vantage key", "manual_rate": "manual rate", "haircut": "haircut",
                    "long_options": "buying options to open"}
            parts = []
            for k in changed:
                v = self.settings.get(k)
                if k == "av_key":
                    parts.append("Alpha Vantage key updated")
                elif k == "ind_alerts":
                    parts.append("indicator alerts: " + (", ".join(alerts.describe(x) for x in v if x["on"]) or "none on"))
                elif k == "auto_refresh":
                    parts.append(f"auto-refresh {'every ' + str(v) + ' min' if v else 'off'}")
                elif k == "eod_summary":
                    parts.append(f"end-of-day summary {'on' if v else 'off'}")
                elif k == "long_options":
                    parts.append(f"buying options to open {'on' if v else 'off'}")
                else:
                    parts.append(f"{nice.get(k, k)} {v if v is not None else 'cleared'}{'%' if v is not None else ''}")
            self.led.event("Settings", "Settings changed", " · ".join(parts))
        return {"ok": True, "settings": self.settings.all()}

    def _all_tags(self):
        return sorted({t[0] for t in self.db.q("SELECT tag FROM position_tags UNION SELECT tag FROM event_tags")})

    def _tag_counts(self):
        return [{"tag": t[0], "n": t[1]} for t in self.db.q(
            "SELECT tag, COUNT(*) FROM event_tags GROUP BY tag ORDER BY tag")]

    def api_tag_edit(self, op, tag, to=None):
        tag = "#" + tag.lstrip("#")
        with self.db.tx():
            if op == "delete":
                self.db.x("DELETE FROM event_tags WHERE tag=?", (tag,))
                self.db.x("DELETE FROM position_tags WHERE tag=?", (tag,))
                msg = f"Deleted {tag}"
            else:
                to = "#" + str(to or "").strip().lstrip("#").replace(" ", "-").lower()
                if len(to) < 2:
                    return {"error": "Enter a tag name."}
                for tbl, col in (("event_tags", "event_id"), ("position_tags", "position_id")):
                    self.db.x(f"INSERT OR IGNORE INTO {tbl}({col},tag) SELECT {col}, ? FROM {tbl} WHERE tag=?", (to, tag))
                    self.db.x(f"DELETE FROM {tbl} WHERE tag=?", (tag,))
                msg = f"{'Renamed' if op == 'rename' else 'Merged'} {tag} → {to}"
            if self.led.run():
                self.led.event("Settings", "Tags changed", msg)
        return {"ok": True, "tags": self._tag_counts()}

    # ------------------------------------------------------------------ runs
    def api_start_run(self, cash):
        try:
            v = float(str(cash).replace("$", "").replace(",", "").strip())
            rid = self.led.start_run(v)
        except (TradeError, ValueError) as e:
            return {"error": str(e) if isinstance(e, TradeError) else "Enter an amount like 100000"}
        S = self.price()
        if S:
            self.led.snapshot(timeutil.today_ct(), S, S)
        return {"ok": True, "run_id": rid}

    def _final(self):
        S = self.price() or 0
        b = self.led.breakdown(S)
        return S, b

    def api_close_run_preview(self):
        r = self.led.run()
        if not r:
            return {"error": "No open run."}
        S, b = self._final()
        start = dt.date.fromisoformat(r["start_day"])
        today = timeutil.today_ct()
        final_c = b["account_value_c"] + b["accrued_c"]   # closing pays the accrued interest out first
        return {**b, "final_c": final_c, "final": f"{final_c / 100:.2f}", "start": start.strftime("%b %-d, %Y"),
                "end": today.strftime("%b %-d, %Y"), "days": (today - start).days, "start_cash_c": r["start_cash_c"],
                "open_puts": len([p for p in self.led.positions() if p["type"] == "put"]),
                "open_calls": len([p for p in self.led.positions() if p["type"] == "call"]),
                "name": f"ghost-trader-run_{start.isoformat()}_to_{today.isoformat()}.csv"}

    def api_close_run(self, typed):
        pre = self.api_close_run_preview()
        if "error" in pre:
            return pre
        try:
            v = float(str(typed).replace("$", "").replace(",", "").strip())
        except ValueError:
            return {"error": "Type the final value exactly, like 101234.56"}
        if cents(v) != pre["final_c"]:
            return {"error": f"That doesn't match the final value ({money(pre['final_c'])})."}
        path = self._ask_save(pre["name"])
        if not path:
            return {"cancelled": True}
        try:
            return self._close_run(pre, path)
        except OSError as e:
            return {"error": f"Couldn't save the CSV there ({e.strerror}). The run stays open; try another folder."}

    def _close_run(self, pre, path):
        r = self.led.run()
        S = self.price() or 0
        now = timeutil.now()
        with self.db.tx():
            self.led.pay_interest(timeutil.today_ct(), now, force=True)
            av = self.led.snapshot(timeutil.today_ct(), S, S, marks=self.marks(), ts=now)
            p = perf.build(self.led, self.rates, S) or {"summary": {}}
            sm = p["summary"]
            counts = dict(self.db.q("SELECT kind, COUNT(*) FROM events WHERE run_id=? GROUP BY kind", (r["id"],)))
            start = dt.date.fromisoformat(r["start_day"])
            summary = [
                ("Start date", start.isoformat()), ("End date", timeutil.today_ct().isoformat()),
                ("Starting cash", f"{r['start_cash_c'] / 100:.2f}"), ("Final value", f"{av / 100:.2f}"),
                ("Total return", f"{(av / r['start_cash_c'] - 1) * 100:.2f}%"),
                ("Annualized return", f"{sm.get('ann', 0) * 100:.2f}%"),
                (f"{SYMBOL} buy-and-hold, same dates", f"{(sm.get('bh_ret') or 0) * 100:.2f}%"),
                ("T-bills (cash only), same dates", f"{(sm.get('tb_ret') or 0) * 100:.2f}%"),
                ("Premium collected", f"{self.led.premium_collected_c() / 100:.2f}"),
                ("Interest earned", f"{self.led.interest_earned_c() / 100:.2f}"),
                ("Dividends", f"{self.led.dividends_c() / 100:.2f}"),
                ("Trades", counts.get("Trade", 0) + counts.get("Shares", 0)),
                ("Assignments", counts.get("Assigned", 0)), ("Called away", counts.get("Called away", 0)),
                ("Valuation", "account value = cash + collateral + shares at market (interest counted once paid); "
                              "open option prices not counted"),
            ]
            self.led.event("Run", "Run closed", f"Final value {money(av)} · {(av / r['start_cash_c'] - 1) * 100:.2f}% "
                           f"over {(timeutil.today_ct() - start).days} days.", ts=now)
            text = csvout.run_csv(self.led, r["id"], summary)
            self.db.x("UPDATE runs SET closed_at=?, end_day=?, final_value_c=?, csv_name=?, csv_text=? WHERE id=?",
                      (timeutil.iso(now), timeutil.today_ct().isoformat(), av, pre["name"], text, r["id"]))
            # Write the files before the transaction commits: if saving fails, the run stays open.
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(text)
            (config.data_dir() / "runs" / pre["name"]).write_text(text)
        return {"ok": True, "path": str(path), "final_c": av}

    def api_export_run(self, id):
        r = self.db.one("SELECT * FROM runs WHERE id=?", (int(id),))
        if not r or not r["csv_text"]:
            return {"error": "No CSV saved for that run."}
        return self._save_text(r["csv_name"], r["csv_text"])

    # ------------------------------------------------------------------ probability cones (v1.10.0)
    def api_cone(self, id=None, days_back=60, type=None, strike=None, expiry=None, iv=None, symbol=None):
        """What the cone charts need: recent TQQQ closes, today's price, the IV the cone uses, and the open options
        to draw against it (one position for the panel's mini cone, all of them for Portfolio). With type/strike/
        expiry (and the quote's iv), it's the ticket's mini cone for an option you haven't sold yet (v1.12.3)."""
        sym = watch.clean_symbol(symbol) if symbol else SYMBOL
        if id is not None and not symbol and self.led.run():
            pp = self.led.position(int(id))
            sym = pp["symbol"] if pp else SYMBOL
        sym = sym or SYMBOL
        S = self.spot(sym)
        if not S:
            return {"error": f"No {sym} price yet."}
        today = timeutil.today_ct()
        since = (today - dt.timedelta(days=int(days_back))).isoformat()
        bars = (self.ind.data.get("tqqq") or {}).get("value") or [] if sym == SYMBOL else []
        closes = [(b["day"], b["close"]) for b in sorted(bars, key=lambda b: b["day"]) if b["day"] >= since]
        if sym != SYMBOL:
            try:
                got = self.provider.daily_closes(dt.date.fromisoformat(since), today, symbol=sym)
                closes = sorted((d, c) for d, c in got.items())
            except Exception as e:  # noqa: BLE001
                log.warning("cone closes %s: %s", sym, e)
        if len(closes) < 5 and sym == SYMBOL:
            closes = [(r[0], r[1]) for r in self.db.q("SELECT day, close FROM prices WHERE symbol=? AND day>=? ORDER BY day",
                                                     (SYMBOL, since))]
        if closes and closes[-1][0] == today.isoformat():
            closes[-1] = (closes[-1][0], S)
        else:
            closes.append((today.isoformat(), S))
        prospect = strike is not None and expiry and type in ("put", "call")
        ps = [] if prospect else [p for p in self.led.positions() if p["symbol"] == sym]
        if id is not None:
            ps = [p for p in ps if p["id"] == int(id)]
        pos, ivs = [], []
        if prospect:
            k, ex = float(strike), dt.date.fromisoformat(str(expiry))
            iv = float(iv) if iv else None
            if iv:
                ivs.append(iv)
            pos.append({"id": None, "type": type, "side": "short", "strike": k, "expiry": ex.isoformat(), "qty": None,
                        "label": f"{timeutil.fmt_exp(ex)} {strike_txt(k)} {type.title()} (this ticket)",
                        "dte": (ex - today).days, "iv": iv})
            id = "ticket"
        for p in ps:
            q = None
            try:
                q = self.quotes.quote(p["expiry"], p["type"], p["strike"], fresh=False, symbol=sym)
            except Exception:  # noqa: BLE001
                pass
            iv = (q or {}).get("iv")
            if iv:
                ivs.append(iv)
            pos.append({"id": p["id"], "type": p["type"], "side": p["side"], "strike": p["strike"], "expiry": p["expiry"],
                        "qty": p["open_qty"], "label": f"{timeutil.fmt_exp(dt.date.fromisoformat(p['expiry']))} {strike_txt(p['strike'])} {p['type'].title()}",
                        "dte": (dt.date.fromisoformat(p["expiry"]) - today).days, "iv": iv})
        hist = ivhist.history(self.db, (today - dt.timedelta(days=10)).isoformat()) if sym == SYMBOL else []
        if id is not None and ivs:
            iv, src = ivs[0], "this option's IV"
        elif hist:
            iv, src = hist[-1][1], "TQQQ's 30-day at-the-money IV"
        elif ivs:
            iv, src = sum(ivs) / len(ivs), "the average IV of your open options"
        else:
            iv, src = (0.6, "a typical IV for TQQQ (no quote yet)") if sym == SYMBOL else (0.4, f"a typical IV for {sym} (no quote yet)")
        horizon = max([p["dte"] for p in pos] + [30 if id is None else 1])
        return {"symbol": sym, "today": today.isoformat(), "price": S, "closes": closes, "iv": iv, "iv_src": src,
                "rate": (self.rates.for_day(today) or 0) / 100, "horizon": horizon, "positions": pos}

    # ------------------------------------------------------------------ roll map (v1.20.0)
    ROLL_EXPIRIES = 3

    def api_roll_map(self, id):
        """Rolling a short option = buy it back, then sell a later one. This only maps the options: step 1 (buy to
        close the one you hold) and, for each candidate, step 2 (sell to open the new one), with the net credit or
        debit and the new option's chances. Nothing is placed; each step opens its own ticket in the app."""
        p = self.led.position(int(id)) if self.led.run() else None
        if not p or p["status"] != "open" or p["side"] != "short":
            return {"error": "Roll maps are for open short options."}
        sym = p["symbol"]
        S = self.spot(sym)
        today = timeutil.today_ct()
        rate = self.rates.for_day(today) or 0.0
        try:
            q0 = self.quotes.quote(p["expiry"], p["type"], p["strike"], fresh=False, symbol=sym)
        except Exception as e:  # noqa: BLE001
            return {"error": f"Couldn't get a quote for {p['label']}: {e}"}
        if not q0 or not q0.get("ask"):
            return {"error": f"No ask to buy {p['label']} back at right now."}
        close_px = self.default_fill(q0, "buy")
        qty, typ, k0 = p["open_qty"], p["type"], p["strike"]
        try:
            exps = [e for e in self.quotes.expirations(symbol=sym) if e > p["expiry"]][:self.ROLL_EXPIRIES]
        except Exception as e:  # noqa: BLE001
            return {"error": f"No expiration list: {e}"}
        safer = -1 if typ == "put" else 1           # puts roll down, calls roll up: further from the money
        rolls, asof, stale = [], None, bool(q0.get("stale"))
        for e in exps:
            try:
                c = self.quotes.chain(e, symbol=sym)
            except Exception as ex:  # noqa: BLE001
                log.warning("roll map %s: %s", e, ex)
                continue
            asof = min(asof, c["asof"]) if asof else c["asof"]
            stale = stale or bool(c.get("stale"))
            rows = {x["strike"]: x for x in c["rows"] if x["type"] == typ and (x.get("bid") or 0) > 0}
            picks, seen = [], set()
            want = [(0.0, "same strike")] + [(f, f"about {f * 100:.0f}% further from the money") for f in (0.02, 0.05)]
            for frac, why in want:
                tgt = k0 * (1 + safer * frac)
                ok = sorted((k for k in rows if (k - k0) * safer >= 0), key=lambda k: abs(k - tgt))
                if ok and ok[0] not in seen:
                    seen.add(ok[0])
                    picks.append((ok[0], why))
            for k, why in picks:
                x = rows[k]
                q = {"bid": x["bid"], "ask": x["ask"], "mid": x.get("mid") or round((x["bid"] + x["ask"]) / 2, 2)}
                px = self.default_fill(q, "sell")
                dte = (dt.date.fromisoformat(e) - today).days
                net_ps = round(px - close_px, 2)
                move = "Roll out" + ("" if k == k0 else (" and down" if typ == "put" else " and up") + f" ${abs(k - k0):g}")
                rolls.append({"expiry": e, "exp_label": timeutil.fmt_exp(e), "strike": k, "dte": dte, "added": (dt.date.fromisoformat(e) - dt.date.fromisoformat(p["expiry"])).days,
                              "move": move, "bid": x["bid"], "ask": x["ask"], "price": px, "net_ps": net_ps,
                              "net_c": cents(net_ps * 100 * qty), "credit": net_ps >= 0,
                              "collateral_c": cents(k * 100 * qty) if typ == "put" else None,
                              "chances": self._chances(typ, S, k, px, dte, x.get("iv"), rate), "iv": x.get("iv"),
                              "label": f"{timeutil.fmt_exp(e)} {strike_txt(k)} {typ.title()}"})
        return {"symbol": sym, "position": {"id": p["id"], "symbol": sym, "label": p["label"], "type": typ, "strike": k0, "expiry": p["expiry"], "qty": qty,
                             "dte": (dt.date.fromisoformat(p["expiry"]) - today).days, "collateral_c": p["collateral_c"],
                             "open_price": p["open_price"]},
                "S": S, "close_px": close_px, "close_c": cents(close_px * 100 * qty), "rolls": rolls,
                "asof": asof and timeutil.fmt_ct(asof), "stale": stale or not self._market()["open"],
                "chances_now": self._chances(typ, S, k0, close_px, (dt.date.fromisoformat(p["expiry"]) - today).days, q0.get("iv"), rate)}

    # ------------------------------------------------------------------ backup & restore (v1.9.0)
    BACKUP_LABELS = {"startup": "at startup", "pre-update": "before an update", "manual": "by you",
                     "pre-restore": "before a restore"}

    def _backups_dir(self):
        return config.data_dir() / "backups"

    def api_backups(self):
        out = []
        for f in sorted(self._backups_dir().glob("ledger-*.db"), key=lambda f: (f.stat().st_mtime_ns, f.name), reverse=True):
            parts = f.stem.split("-", 3)          # ledger-YYYYMMDD-HHMMSS-label
            label = parts[3] if len(parts) > 3 else ""
            when = dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc)
            out.append({"name": f.name, "when": timeutil.fmt_ct(when, with_date=True), "why": self.BACKUP_LABELS.get(label, label),
                        "kb": max(1, round(f.stat().st_size / 1024))})
        return {"backups": out, "folder": str(self._backups_dir()), "keep": 30}

    def api_backup_now(self):
        p = self.backup("manual")
        return {"ok": True, "name": p.name, **self.api_backups()}

    def api_export_ledger(self):
        name = f"ghost-trader-ledger-{timeutil.today_ct().isoformat()}.db"
        path = self._ask_save(name)
        if not path:
            return {"cancelled": True}
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db.backup(path)
        return {"ok": True, "path": str(path)}

    def _restore_source(self, name=None, data=None):
        """The file a restore would come from: an in-app backup by name, or an uploaded file (base64)."""
        if name:
            f = self._backups_dir() / Path(name).name
            if not f.exists() or not f.name.startswith("ledger-"):
                raise ValueError("That backup isn't there any more.")
            return f
        if data:
            import base64
            f = config.data_dir() / "restore-upload.db"
            f.write_bytes(base64.b64decode(data.split(",", 1)[-1]))
            return f
        raise ValueError("Pick a backup or a file to restore.")

    def api_restore_preview(self, name=None, data=None, filename=None):
        try:
            src = self._restore_source(name, data)
            info = dbm.inspect_ledger(src)
        except ValueError as e:
            return {"error": str(e)}
        cur = dbm.inspect_ledger(config.db_path(), live=True)
        fmt = lambda i: {**i, "run_start_txt": i["run_start"] and timeutil.fmt_date(i["run_start"]),
                         "last_txt": i["last_event"] and timeutil.fmt_ct(timeutil.parse(i["last_event"]), with_et=False, with_date=True),
                         "last_day_txt": i["last_day"] and timeutil.fmt_date(i["last_day"])}
        label = filename or "The chosen file"
        if name:
            b = next((x for x in self.api_backups()["backups"] if x["name"] == name), None)
            label = f"Backup {b['when'].split(' (')[0]}" if b else name
        return {"ok": True, "source": name or "upload", "label": label,
                "backup": fmt(info), "current": fmt(cur)}

    def api_restore_apply(self, source):
        src = self._backups_dir() / Path(source).name if source != "upload" else config.data_dir() / "restore-upload.db"
        try:
            info = dbm.inspect_ledger(src)
        except (ValueError, FileNotFoundError) as e:
            return {"error": str(e)}
        safety = self.backup("pre-restore")
        what = Path(source).name if source != "upload" else "a file you chose"
        bits = [f"Restored the ledger from {what}"]
        if info["last_event"]:
            bits.append(f"last activity in it {timeutil.fmt_ct(timeutil.parse(info['last_event']), with_date=True)}")
        bits.append(f"the ledger as it was just before is saved as {safety.name}")
        (config.data_dir() / "restore-note.txt").write_text("; ".join(bits) + ".")
        log.info("restoring ledger from %s (safety copy %s)", src, safety)
        self.restore_backup(src)
        if source == "upload":
            src.unlink(missing_ok=True)
        self.request_restart()
        return {"ok": True, "restarting": True}

    # ------------------------------------------------------------------ files & folders
    def _ask_save(self, name):
        if self.window is not None:
            return self.window.save_dialog(name)
        return str(Path.home() / "Downloads" / name)

    def _save_text(self, name, text):
        path = self._ask_save(name)
        if not path:
            return {"cancelled": True}
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text)
        return {"ok": True, "path": str(path)}

    LINKS = {"av_key": "https://www.alphavantage.co/support/#api-key"}

    def api_manual(self):
        """The user manual as HTML plus a table of contents, for the Help tab (works offline)."""
        try:
            md = manual.load()
        except OSError as e:
            return {"error": f"Couldn't read the manual ({e})."}
        body, toc = manual.render(md)
        return {"html": body, "toc": toc, "version": __version__}

    def api_open_manual_link(self, url):
        """Open an outside link from the manual in the default browser. Only URLs written in the manual."""
        url = str(url or "")
        try:
            known = url.startswith("https://") and f"]({url})" in manual.load()
        except OSError:
            known = False
        if not known:
            return {"error": "That link isn't in the manual."}
        try:
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as e:
            return {"error": f"Couldn't open a browser ({e})."}
        return {"ok": True}

    def api_open_link(self, name):
        url = self.LINKS.get(name)
        if not url:
            return {"error": "Unknown link."}
        try:
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return {"ok": True, "url": url}
        except OSError as e:
            return {"error": f"Couldn't open your browser: {e}. The page is {url}"}

    def api_open_folder(self):
        try:
            subprocess.Popen(["xdg-open", str(config.data_dir())], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return {"ok": True}
        except OSError as e:
            return {"error": f"Couldn't open the folder: {e}"}

    def _check_alerts(self):
        """After the indicators refresh: notify about any alert that just crossed its level."""
        if self.demo and not self.settings.get("ind_alerts"):
            return
        try:
            alerts.check(self.ind.snapshot(), self.settings, notify.send, self.led)
        except Exception:  # noqa: BLE001
            log.exception("indicator alerts")

    def api_refresh_open(self):
        """Auto-refresh while the market is open: TQQQ, every open position's chain, and the indicators."""
        if not marketcal.is_open(timeutil.now()):
            return {"ok": False, "closed": True}
        errs = []
        try:
            self.quotes.underlying(fresh=True)
        except Exception as e:  # noqa: BLE001
            errs.append(str(e))
        for sym, exp in sorted({(p["symbol"], p["expiry"]) for p in self.led.positions()}):
            try:
                self.quotes.chain(exp, fresh=True, symbol=sym)
            except Exception as e:  # noqa: BLE001
                errs.append(f"{sym} {exp}: {e}")
        try:
            self._watch_snap(watch.clean_list(self.settings.get("watchlist")), refresh=True)
        except Exception:  # noqa: BLE001
            log.exception("watchlist refresh")
        self.data_asof = timeutil.now()
        self.ind.warm()
        threading.Thread(target=ivhist.record_safe, args=(self,), daemon=True).start()
        return {"ok": not errs, "errors": errs, "asof": timeutil.fmt_ct(self.data_asof)}

    # ------------------------------------------------------------------ readings vs outcomes
    OUTCOME_GROUPS = {
        "stoch14": ("stoch14_k", [(None, 20, "≤ 20 (oversold zone)"), (20, 80, "20–80"), (80, None, "≥ 80 (overbought zone)")]),
        "stoch30": ("stoch30_k", [(None, 20, "≤ 20"), (20, 80, "20–80"), (80, None, "≥ 80")]),
        "stoch60": ("stoch60_k", [(None, 20, "≤ 20"), (20, 80, "20–80"), (80, None, "≥ 80")]),
        "stoch180": ("stoch180_k", [(None, 20, "≤ 20"), (20, 80, "20–80"), (80, None, "≥ 80")]),
        "vix": ("vix", [(None, 15, "under 15"), (15, 20, "15–20"), (20, 30, "20–30"), (30, None, "30 and up")]),
        "fg": ("fg", [(None, 25, "Extreme fear (0–24)"), (25, 45, "Fear (25–44)"), (45, 56, "Neutral (45–55)"),
                      (56, 76, "Greed (56–75)"), (76, None, "Extreme greed (76–100)")]),
    }

    RANGE_DAYS = {"14D": 14, "1M": 31, "3M": 92, "6M": 183, "1Y": 366, "5Y": 1827}

    def api_outcomes(self, by="stoch14", range=None):
        """Finished short options grouped by a reading saved when they were opened: win rate, premium kept, results."""
        key, bands = self.OUTCOME_GROUPS.get(by, self.OUTCOME_GROUPS["stoch14"])
        rng = range if range in self.RANGE_DAYS else (self.settings.get("out_range") or "3M")
        r = self.led.run()
        rows = []
        if r:
            rows = self.db.q(
                "SELECT p.*, rd.data AS rdata FROM positions p "
                "JOIN events e ON e.position_id=p.id AND e.kind='Trade' AND e.data LIKE '%\"sell_to_open\"%' "
                "JOIN trade_readings rd ON rd.event_id=e.id "
                "WHERE p.run_id=? AND p.side='short' AND p.status!='open' AND p.opened_at>=? GROUP BY p.id",
                (r["id"], timeutil.iso(timeutil.now() - dt.timedelta(days=self.RANGE_DAYS.get(rng, 92)))))
        groups = [{"label": lab, "n": 0, "wins": 0, "expired": 0, "assigned": 0, "kept": [], "result_c": 0, "ids": []}
                  for _, _, lab in bands]
        unread = 0
        for p in rows:
            v = json.loads(p["rdata"]).get(key)
            if v is None:
                unread += 1
                continue
            g = next(g for (lo, hi, _), g in zip(bands, groups) if (lo is None or v >= lo) and (hi is None or v < hi))
            prem = cents(p["open_price"]) * 100 * p["qty"]
            res = p["realized_c"]
            if p["status"] == "assigned" and p["type"] == "put":
                ev = self.db.one("SELECT data FROM events WHERE position_id=? AND kind='Assigned'", (p["id"],))
                close = json.loads(ev[0]).get("close") if ev else None
                if close is not None:  # mark the shares at the closing price they were assigned on
                    res += cents((close - p["strike"]) * 100 * p["qty"])
            g["n"] += 1
            g["wins"] += res > 0
            g["expired"] += p["status"] == "expired"
            g["assigned"] += p["status"] in ("assigned", "called")
            g["kept"].append(p["realized_c"] / prem if prem else 0)
            g["result_c"] += res
            g["ids"].append(p["id"])
        out = []
        for g in groups:
            n = g["n"]
            out.append({"label": g["label"], "n": n, "win_rate": g["wins"] / n if n else None,
                        "kept": sum(g["kept"]) / n if n else None, "expired": g["expired"], "assigned": g["assigned"],
                        "avg_result_c": round(g["result_c"] / n) if n else None, "ids": g["ids"]})
        return {"by": by, "range": rng, "groups": out, "total": len(rows) - unread, "without": unread,
                "options": [["stoch14", "Stochastic 14,3,3"], ["stoch30", "30-day"], ["stoch60", "60-day"],
                            ["stoch180", "180-day"], ["vix", "VIX"], ["fg", "Fear & Greed"]]}

    def api_refresh_quote(self, expiry, type, strike, symbol=None):
        try:
            sym = watch.clean_symbol(symbol) if symbol else SYMBOL
            self.quotes.chain(expiry, fresh=True, symbol=sym or SYMBOL)
            if sym and sym != SYMBOL:
                self.quotes.symbol_quote(sym, fresh=True)
            else:
                self.quotes.underlying(fresh=True)
            return {"ok": True}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}


def _hm(hhmm):
    """'14:30' -> '2:30 PM'."""
    return dt.datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p") if hhmm else ""


def _days(a, b):
    d = a
    while d <= b:
        yield d
        d += dt.timedelta(days=1)


ACTION_WORDS = {"sell_to_open": "Opened", "buy_to_open": "Opened", "buy_to_close": "Closed", "sell_to_close": "Closed",
                "buy_shares": "Bought shares", "sell_shares": "Sold shares"}


def intr_full(coll_c, rate, days):
    """Interest on a put's collateral over its whole life, in dollars (used for its return if it expires worthless)."""
    return coll_c / 100 * (rate or 0) / 100 * days / 365


def _pubpos(p):
    if not p:
        return None
    return {k: p[k] for k in ("id", "symbol", "type", "side", "expiry", "strike", "qty", "open_qty", "open_price", "status",
                              "collateral_c", "note", "lot_id", "label", "tags", "realized_c")} | {
        "opened": timeutil.fmt_date(timeutil.parse(p["opened_at"]).astimezone(timeutil.CT).date()),
        "exp_label": timeutil.fmt_exp(p["expiry"]),
        "kind": ("Short put" if p["type"] == "put" else "Covered call") if p["side"] == "short"
        else ("Long put" if p["type"] == "put" else "Long call")}


def method_names(app):
    return {n[4:] for n in dir(app) if n.startswith("api_")}

