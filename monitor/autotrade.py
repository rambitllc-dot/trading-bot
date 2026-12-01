"""Autopilot (practice): runs the strategy by itself in a separate Alpaca PAPER account. No real money.

Same rules as the monitor uses for your IB book:
  - 5 stocks, equal weight (20% each), bought from the top of the ranking (score 80+)
  - 4.5% trailing stop (4.5% below the highest price since bought, only moves up), 2-to-1 target (levels.py)
  - a stop or target hit -> sell right away and buy the strongest stock not owned
  - swaps when a clearly stronger stock appears (each stock every 2 business days at most); WEAK / LOSING holdings first in line (rotation.py)
  - nothing bought back within 30 days of selling it

Two steps:
  plan     every evening, inside the monitor run: reads the paper account, applies the rules, and writes
           autotrade/plan.json (what to sell, what to buy, each holding's stop and target, backups).
  execute  every 30 minutes from the always-on bot loop, but only while the market is open:
           - once per new plan: sells, then buys (market orders, dollar amounts, fractional shares)
           - every round: a holding at its stop or target is sold and replaced right away
Safety: paper account only (AUTO_LIVE False); buys only stocks from the plan; no single buy over 25% of the
account; never sells a stock the same day it was bought; pause switch in autotrade/switch.json; every trade
is logged to autotrade/log.csv and sent to Telegram.
"""
import csv
import datetime as dt
import json
import math
import os
import sys
import time

import collections

from . import config, earnings, levels, performance, regime, rotation, sectors, storage
from .alpaca import Alpaca, AlpacaError

PLAN_FILE = os.path.join(config.AUTO_DIR, "plan.json")
STATE_FILE = os.path.join(config.AUTO_DIR, "state.json")
LOG_FILE = os.path.join(config.AUTO_DIR, "log.csv")
SWITCH_FILE = os.path.join(config.AUTO_DIR, "switch.json")
STALE_DAYS = 4  # don't trade on a plan older than this (e.g. the evening run failed for days)
LABEL = "🤖 Autopilot (practice account)"
MAX_ORDER_PCT = config.AUTO_MAX_ORDER_PCT


def configure(plan_file=None, state_file=None, log_file=None, switch_file=None, label=None, max_order_pct=None):
    """Point the engine at another account's files (used by ib_trader on the Mac)."""
    g = globals()
    for name, val in (("PLAN_FILE", plan_file), ("STATE_FILE", state_file), ("LOG_FILE", log_file),
                      ("SWITCH_FILE", switch_file), ("LABEL", label), ("MAX_ORDER_PCT", max_order_pct)):
        if val is not None:
            g[name] = val


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(json.dumps(obj, indent=1) + "\n")


def load_state():
    s = load_json(STATE_FILE, {})
    for k in ("bought", "sold"):
        s.setdefault(k, {})
    s.setdefault("executed", None)
    return s


def paused():
    return bool(load_json(SWITCH_FILE, {}).get("paused"))


def client_from_env():
    k, s = os.environ.get("ALPACA_AUTO_KEY"), os.environ.get("ALPACA_AUTO_SECRET")
    return Alpaca(k, s, live=config.AUTO_LIVE) if k and s else None


def notify(text):
    try:
        from .notifier import _telegram
        return _telegram(LABEL + "\n" + text)
    except Exception as e:  # noqa: BLE001 - a message problem must never stop trading logic
        return f"telegram failed: {e}"


def log(action, ticker, dollars, price, reason, when=None):
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "action", "ticker", "dollars", "price", "reason"])
        w.writerow([when or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), action, ticker,
                    f"{dollars:.2f}" if dollars is not None else "", f"{price:.2f}" if price else "", reason])


def recently_sold(state, today, con=None):
    cutoff = (dt.date.fromisoformat(today) - dt.timedelta(days=config.ROTATION_NO_REBUY_DAYS)).isoformat()
    out = {t for t, d in state["sold"].items() if d >= cutoff}
    if con is not None:
        try:
            out |= {r[0] for r in con.execute("SELECT sell FROM rotation_log WHERE asof>=?", (cutoff,))}
        except Exception:  # noqa: BLE001 - no rotation yet
            pass
    return out


def book_rows(positions, state):
    rows = []
    for p in positions:
        sym, mv, cost = p["symbol"], float(p["market_value"]), float(p["cost_basis"])
        rows.append({"position_id": f"{sym}-shares", "ticker": sym, "asset_type": "shares", "contracts": float(p["qty"]),
                     "entry_price": float(p["avg_entry_price"]), "mark": float(p["current_price"]), "value": mv,
                     "cost": cost, "pnl": mv - cost, "pnl_pct": (mv - cost) / cost * 100 if cost else None,
                     "status": "ok", "stop_price": None, "target_price": None, "dte": None,
                     "entry_date": state["bought"].get(sym), "action": "HOLD", "action_reason": ""})
    return rows


# ---------------------------------------------------------------- evening: plan
def plan(asof, bars, sentiment=None, client=None, db=None, plan_file=None):
    client = client or client_from_env()
    if client is None:
        return {"status": "off (add ALPACA_AUTO_KEY / ALPACA_AUTO_SECRET to turn on the practice autopilot)"}
    try:
        acct, positions = client.account(), client.positions()
    except Exception as e:  # noqa: BLE001
        return {"status": f"skipped: couldn't read the practice account ({e})"}
    state = load_state()
    rows = book_rows(positions, state)
    os.makedirs(config.AUTO_DIR, exist_ok=True)
    con = storage.connect(db or config.AUTO_DB)
    try:
        levels.apply(con, asof, rows, bars)
        weather = regime.check(con, asof, bars)
        rot = rotation.run(con, asof, rows, bars, sentiment,
                           earnings.make_blocker(asof) if config.EARNINGS_GUARD else None, weather["storm"])
        rot["weather"] = weather
        equity, cash = float(acct.get("equity") or 0), float(acct.get("cash") or 0)
        p = build_plan(asof, rows, rot, con, equity, cash, state)
        totals = {"value": equity, "cost": sum(r["cost"] for r in rows) + cash, "pnl": sum(r["pnl"] for r in rows)}
        performance.run(con, asof, rows, totals, bars)
    finally:
        con.close()
    p["paused"] = paused()
    save_json(plan_file or PLAN_FILE, p)
    notify(evening_text(p))
    return {"status": f"plan saved: {len(p['sells'])} sell(s), {len(p['buys'])} buy(s), {len(p['stops'])} holding(s) kept",
            "plan": p}


def build_plan(asof, rows, rot, con, equity, cash, state=None, holdings=None):
    """The plan from valued rows (levels + rotation already applied). Same format for the autopilot and IB."""
    state = state or {"bought": {}, "sold": {}}
    holdings = holdings or config.AUTO_HOLDINGS
    safe, storm = config.SAFE_FUND, bool(rot.get("storm"))
    held_all = {r["ticker"] for r in rows}
    held = held_all - config.PARKING  # parking funds aren't stock slots
    value = {r["ticker"]: r.get("value") or 0 for r in rows}
    sells = {r["ticker"]: r["action_reason"] for r in rows
             if r.get("action") == "SELL" and r["ticker"] not in config.PARKING}
    if safe in held_all and not storm:
        sells[safe] = "fair weather again (S&P 500 back above its 200-day average): parked money goes back into stocks"
    if config.PARK_FUND in held_all and storm:
        sells[config.PARK_FUND] = "market storm: S&P 500 money moves to short-term Treasury bills"
    swap_buys = []
    for s in rot.get("suggestions") or []:
        if s["sell"] in held:
            sells.setdefault(s["sell"], s["reason"])
            swap_buys.append({"ticker": s["buy"], "rank": s["buy_rank"], "score": s["buy_score"], "replaces": s["sell"],
                              "reason": f"replaces {s['sell']}: {s['reason']}"})
    soon = rot.get("earnings_soon") or {}
    blocked = recently_sold(state, asof, con) | held | set(sells) | set(soon)
    buys = [b for b in swap_buys if b["ticker"] not in blocked]
    slots = holdings - (len(held) - len([t for t in sells if t != safe]))
    buys = buys[:max(slots, 0)]
    taken = {b["ticker"] for b in buys}
    rows_ranked = con.execute("SELECT ticker, rank, score, uptrend, vol FROM rotation_scores WHERE asof=? ORDER BY rank",
                              (asof,)).fetchall()
    vols = sorted(v for *_, v in rows_ranked if v)
    ref = vols[len(vols) // 2] if vols else None  # the typical stock's daily move

    def size(v):  # 1.0 = an equal share; steadier stocks more, jumpy ones less
        if not config.VOL_SIZING or not v or not ref:
            return 1.0
        return round(min(config.VOL_SIZE_MAX, max(config.VOL_SIZE_MIN, ref / v)), 2)

    ranked = [(t, rk, sc, sz) for t, rk, sc, up, v in rows_ranked
              if (up or not config.UPTREND_REQUIRED) and not sectors.avoided(t) and (sz := size(v))]
    extra = [] if storm else [
        {"ticker": t, "rank": rk, "score": sc, "size": sz,
         "reason": f"rank #{rk} of {len(rows_ranked)}, score {sc:.0f}, uptrend"
                   + (f", {sz:.1f}x size ({'steadier' if sz > 1 else 'jumpier'} than most)" if sz != 1 else "")}
        for t, rk, sc, sz in ranked if sc >= config.ROTATION_MIN_SCORE and t not in blocked and t not in taken]
    # fill empty slots only with money that's really there: cash + sales that no swap buy uses
    per = equity / holdings if holdings else 0
    funded = {b["replaces"] for b in buys}
    free = cash + sum(value.get(t, 0) for t in sells if t not in funded)
    n_fill = min(max(slots - len(buys), 0), int(free // (per * 0.5)) if per > 0 else 0)
    counts = collections.Counter(sectors.sector_of(t) for t in held if t not in sells)  # stocks only
    for b in buys:
        counts[sectors.sector_of(b["ticker"])] += 1
    fill = []
    for x in extra:  # fill empty slots without going over the sector limit
        if len(fill) >= n_fill:
            break
        sec = sectors.sector_of(x["ticker"])
        if not sectors.over_limit(sec, counts[sec] + 1):
            fill.append(x)
            counts[sec] += 1
    buys += fill
    taken |= {b["ticker"] for b in fill}
    reserve = [x for x in extra if x["ticker"] not in taken][:8]
    stops = {r["ticker"]: {"stop": r.get("stop_price"), "target": r.get("target_price"), "rule": r.get("stop_rule"),
                           "weak": bool(r.get("weak")), "peak": r.get("peak")} for r in rows if r["ticker"] not in sells}
    sold_recently = recently_sold(state, asof, con)
    deposit = [] if storm else [
        {"ticker": t, "rank": rk, "score": sc, "size": sz, "sector": sectors.sector_of(t),
         "reason": f"rank #{rk} of {len(rows_ranked)}, score {sc:.0f}"}
        for t, rk, sc, sz in ranked if sc >= config.ROTATION_MIN_SCORE and t not in sold_recently and t not in soon][:40]
    if config.STRATEGY == "themes":  # 8 funds in equal parts, each with its own 200-day switch
        fs = rot.get("funds") or {}
        in_funds = [t for t in config.THEME_FUNDS if (fs.get(t) or {}).get("in", True)]
        out_funds = [t for t in config.THEME_FUNDS if t not in in_funds]
        keep = set(in_funds) | {safe}
        why_out = {t: f"{t} broke below its 200-day average: its share waits in {safe}" for t in out_funds}
        sells = [{"ticker": t, "reason": why_out.get(t, "not part of the 8-fund plan")} for t in held_all if t not in keep]
        buys = [{"ticker": t, "reason": f"8-fund plan: {config.THEME_FUNDS[t]}, 1/{len(config.THEME_FUNDS)} of the account"}
                for t in in_funds]
        return {"id": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "asof": asof,
                "strategy": "themes", "funds": fs, "in_funds": in_funds, "out_funds": out_funds, "fallback": safe,
                "equity": equity, "cash": cash, "sells": sells, "buys": buys, "reserve": [], "stops": {},
                "deposit_candidates": [], "earnings_soon": {}, "storm": storm,
                "weather": (rot.get("weather") or {}).get("text"),
                "holdings": [{k: r.get(k) for k in ("ticker", "value", "pnl", "pnl_pct", "entry_price", "mark",
                                                    "entry_date")} for r in rows]}
    if config.STRATEGY == "index":  # everything in the S&P 500 fund; Treasury bills only in a market storm
        target = safe if storm else config.INDEX_FUND
        why = (f"market storm (S&P 500 at/below its 200-day average): everything waits in {safe}" if storm else
               f"index plan: the whole account goes into {config.INDEX_FUND}"
               + (" (2x the S&P 500)" if config.INDEX_FUND == "SSO" else " (the S&P 500)"))
        sells = {t: why for t in held_all if t != target}
        buys = [{"ticker": target, "reason": why}]
        reserve, deposit, fallback = [], [], target
        stops = {}
        return {"id": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "asof": asof,
                "fallback": fallback, "strategy": "index", "target": target, "equity": equity, "cash": cash,
                "sells": [{"ticker": t, "reason": w} for t, w in sells.items()], "buys": buys, "reserve": reserve,
                "stops": stops, "deposit_candidates": deposit, "earnings_soon": {}, "storm": storm,
                "weather": (rot.get("weather") or {}).get("text"),
                "holdings": [{k: r.get(k) for k in ("ticker", "value", "pnl", "pnl_pct", "entry_price", "mark",
                                                    "stop_price", "target_price", "stop_rule", "weak", "action",
                                                    "entry_date", "prev_stop")} for r in rows]}
    spy_up = con.execute("SELECT uptrend FROM rotation_scores WHERE asof=? AND ticker=?",
                         (asof, config.INDEX_TICKER)).fetchone()
    fallback = config.PARK_FUND if (not storm and spy_up and spy_up[0]) else config.SAFE_FUND
    # parked S&P 500 money funds new stocks when there are free slots and good candidates
    if config.PARK_FUND in held_all and not storm and len(buys) > len([b for b in buys if b.get("replaces")]):
        sells.setdefault(config.PARK_FUND, "free stock slot and a strong candidate: parked S&P 500 money goes to stocks")
    return {"id": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "asof": asof, "fallback": fallback,
            "equity": equity, "cash": cash, "sells": [{"ticker": t, "reason": why} for t, why in sells.items()],
            "buys": buys, "reserve": reserve, "stops": stops, "deposit_candidates": deposit, "earnings_soon": soon,
            "storm": storm, "weather": (rot.get("weather") or {}).get("text"),
            "holdings": [{k: r.get(k) for k in ("ticker", "value", "pnl", "pnl_pct", "entry_price", "mark", "stop_price",
                                                "target_price", "stop_rule", "weak", "action", "entry_date", "prev_stop")}
                         for r in rows]}


def evening_text(p):
    first = None
    L = [f"Evening report {p['asof']} · account ${p['equity']:,.2f} (cash ${p['cash']:,.2f})"
         + (" · PAUSED" if p.get("paused") else ""), ("⛈ " if p.get("storm") else "🌤 ") + (p.get("weather") or ""), ""]
    for h in p["holdings"]:
        if h["ticker"] in {s["ticker"] for s in p["sells"]}:
            continue
        line = f"{'🟠' if h.get('weak') else '⚪'} {h['ticker']} {h['mark']:,.2f} ({(h.get('pnl_pct') or 0):+.1f}%)"
        if h.get("stop_price"):
            line += f" · stop {h['stop_price']:,.2f}"
            if h.get("prev_stop") and h["stop_price"] > h["prev_stop"] + 0.005:
                line += f" (raised from {h['prev_stop']:,.2f})"
        if h.get("target_price"):
            line += f" · target {h['target_price']:,.2f}"
        L.append(line + (" · WEAK" if h.get("weak") else ""))
    if not p["holdings"]:
        L.append("No holdings yet.")
    L.append("")
    if p["sells"] or p["buys"]:
        L.append("At the next market open I will:")
        L += [f"🔴 SELL {s['ticker']}: {s['reason'][:180]}" for s in p["sells"]]
        L += [f"🟢 BUY {b['ticker']} (20% of the account): {b['reason'][:180]}" for b in p["buys"]]
    else:
        L.append("No trades planned. I'll watch the stops and targets every 30 minutes while the market is open.")
    if p.get("reserve"):
        first = ", ".join(x["ticker"] for x in p["reserve"][:3])
        L.append(f"If a stock hits its stop, it's replaced by the next strongest: {first}.")
    return "\n".join(L)


# ---------------------------------------------------------------- market hours: execute
def wait_filled(client, order, seconds=45):
    oid = (order or {}).get("id")
    end = time.time() + seconds
    while oid and time.time() < end:
        o = client.order(oid)
        if o.get("status") == "filled":
            return o
        if o.get("status") in ("canceled", "rejected", "expired"):
            return o
        time.sleep(3)
    return client.order(oid) if oid else {}


def _price(o):
    try:
        return float(o.get("filled_avg_price") or 0) or None
    except (TypeError, ValueError):
        return None


def themes_round(client, p, state, today):
    """8-fund plan, every round: hold each fund whose switch is "in" (1/8 of the account each, whole shares, bought
    once and then left alone), park the shares of "out" funds and any spare cash in SGOV. Never sells what was
    bought today. Quiet when there's nothing to do."""
    safe = config.SAFE_FUND
    fs = p.get("funds") or {}
    in_funds = [t for t in config.THEME_FUNDS if (fs.get(t) or {}).get("in", True)]
    keep = set(in_funds) | {safe} | set(getattr(config, "HOLD_ONLY", ()))
    lines, skip = [], state.setdefault("themes_skip", {})
    positions = client.positions()
    for x in positions:  # 1) sell what the plan doesn't hold (funds switched out, old stocks)
        t = x["symbol"]
        if t in keep or float(x["qty"]) <= 0 or state["bought"].get(t) == today or skip.get("sell-" + t) == today:
            continue
        try:
            o = wait_filled(client, client.close(t))
        except AlpacaError as e:
            skip["sell-" + t] = today
            lines.append(f"✋ Please SELL {t} yourself in the IB app ({str(e)[:120]}).")
            continue
        fill = _price(o)
        val = fill * abs(float(x["qty"])) if fill else float(x["market_value"])
        state["sold"][t] = today
        why = (f"its switch is out (below its 200-day average); its share goes to {safe}" if t in config.THEME_FUNDS
               else "not part of the 8-fund plan")
        log("SELL", t, val, fill, why)
        lines.append(f"🔴 SELL {t} (~${val:,.2f}): {why}")
    held = {x["symbol"]: x for x in client.positions()}
    acct = client.account()
    equity, cash = float(acct["equity"]), float(acct["cash"])
    share = equity / len(config.THEME_FUNDS)
    sgov_val = float(held[safe]["market_value"]) if safe in held and state["bought"].get(safe) != today else 0.0
    price = getattr(client, "price", None)
    missing, cost, waiting = [], {}, []
    for t in in_funds:  # only funds the money can really buy (whole shares, max 35% of the account per share)
        if t in held or skip.get(t) == today:
            continue
        px = price(t) if callable(price) else None
        if px is None:
            missing.append(t)
            cost[t] = share
        elif px <= share:
            missing.append(t)
            cost[t] = share
        elif px <= equity * config.MAX_POSITION_PCT / 100 and px * 1.01 <= cash - 1 + sgov_val:
            missing.append(t)
            cost[t] = px * 1.01
        else:
            waiting.append((t, px))
    if waiting and state.get("themes_waiting_note") != [t for t, _ in waiting]:
        state["themes_waiting_note"] = [t for t, _ in waiting]  # said once, not every day
        lines.append("⏳ " + ", ".join(f"{t} (1 share ${px:,.2f})" for t, px in waiting)
                     + f" can't be bought yet: one share is more than {config.MAX_POSITION_PCT}% of the account. "
                     f"Its share stays in {safe}; it's bought automatically once the account is big enough.")
    need = sum(cost.values())
    if missing and need > cash - 1 and safe in held and state["bought"].get(safe) != today:
        px = float(held[safe]["current_price"]) or 100.0  # 2) free money from SGOV for the funds to buy
        qty = min(int(float(held[safe]["qty"])), math.ceil((need - (cash - 1)) / px))
        if qty >= 1:
            try:
                o = wait_filled(client, client.sell(safe, qty))
                log("SELL", safe, qty * px, _price(o), "money for the 8-fund plan")
                lines.append(f"🔴 SELL {qty} {safe} (~${qty * px:,.2f}) to buy the plan's funds")
            except AlpacaError as e:
                lines.append(f"⚠️ Couldn't sell {safe} to fund the plan: {str(e)[:120]}")
    for t in missing:  # 3) buy each missing fund: 1/8 of the account, whole shares
        cash = float(client.account()["cash"])
        dollars = round(min(cost.get(t, share), cash - 1), 2)
        if dollars < 5:
            break
        try:
            try:
                o = wait_filled(client, client.buy(t, dollars))
            except AlpacaError as e:
                one = one_share_dollars(client, t, dollars) if "whole share" in str(e) else None
                if not one:
                    raise
                o = wait_filled(client, client.buy(t, one))
                dollars = one
        except AlpacaError as e:
            skip[t] = today
            lines.append(f"⚠️ {t} ({config.THEME_FUNDS[t]}) not bought today: {str(e)[:140]}")
            continue
        state["bought"][t] = today
        fill = _price(o)
        log("BUY", t, dollars, fill, f"8-fund plan: {config.THEME_FUNDS[t]}")
        lines.append(f"🟢 BUY {t} ({config.THEME_FUNDS[t]}) with ~${dollars:,.2f}" + (f" at {fill:,.2f}" if fill else ""))
    now_held = {x["symbol"]: x for x in client.positions()}
    if not config.FUND_SWITCH and in_funds and all(t in now_held for t in in_funds):
        # every holding bought: new money (and SGOV) buys more of whichever holding is smallest in value,
        # unless a buy-below stock (BUY_BELOW) is under its price: then it buys that instead
        t = min(in_funds, key=lambda k: float(now_held[k]["market_value"]))
        px = price(t) if callable(price) else None
        for b, limit in getattr(config, "BUY_BELOW", {}).items():
            bpx = price(b) if callable(price) else None
            if bpx and bpx < limit:
                if state.get("buy_below_note", {}).get(b) != today:
                    state.setdefault("buy_below_note", {})[b] = today
                    lines.append(f"🎯 {b} is ${bpx:,.2f}, below your ${limit:,.0f} level: new money buys {b} now")
                t, px = b, bpx
                break
        cash = float(client.account()["cash"])
        sg = now_held.get(safe)
        sg_ok = sg is not None and state["bought"].get(safe) != today and float(sg["qty"]) >= 1
        sg_val = float(sg["market_value"]) if sg_ok else 0.0
        if ((t in now_held or t in getattr(config, "BUY_BELOW", {})) and px and cash - 1 < px * 1.01 <= cash - 1 + sg_val
                and skip.get("more-" + t) != today):  # cash alone is short, cash + SGOV is enough: sell just enough SGOV
            sg_px = float(sg["current_price"]) or 100.0
            qty = min(int(float(sg["qty"])), math.ceil((px * 1.01 - (cash - 1)) / sg_px))
            try:
                o = wait_filled(client, client.sell(safe, qty))
                log("SELL", safe, qty * sg_px, _price(o), f"with the cash, enough for 1 more {t}")
                lines.append(f"🔴 SELL {qty} {safe} (~${qty * sg_px:,.2f}): together with the cash it buys 1 more {t}")
                cash = float(client.account()["cash"])
            except AlpacaError as e:
                skip["more-" + t] = today
                lines.append(f"⚠️ Couldn't sell {safe} to buy more {t}: {str(e)[:120]}")
        if ((t in now_held or t in getattr(config, "BUY_BELOW", {})) and px and cash - 1 >= px
                and skip.get("more-" + t) != today):
            try:
                o = wait_filled(client, client.buy(t, round(cash - 1, 2)))
                state["bought"][t] = today
                log("BUY", t, cash - 1, _price(o), "new money: more of the single holding")
                lines.append(f"🟢 BUY more {t} with ~${cash - 1:,.2f} (new money)")
            except AlpacaError as e:
                skip["more-" + t] = today
                if "whole share" not in str(e):
                    lines.append(f"⚠️ Couldn't buy more {t}: {str(e)[:120]}")
    cash = float(client.account()["cash"])  # 4) spare cash -> SGOV (whole shares); never a fund it can't buy
    px = price(safe) if callable(price) else None
    still = [t for t in missing if t not in {x["symbol"] for x in client.positions()} and skip.get(t) != today]
    if getattr(config, "PARK_SPARE_CASH", True) and px and cash - 1 >= px and skip.get("park") != today and not still:
        try:
            o = wait_filled(client, client.buy(safe, round(cash - 1, 2)))
            state["bought"][safe] = today
            log("BUY", safe, cash - 1, _price(o), "spare cash / switched-out funds")
            lines.append(f"🟢 BUY {safe} with ~${cash - 1:,.2f}: spare cash and the shares of funds that are out")
        except AlpacaError as e:
            skip["park"] = today
            if "whole share" not in str(e):
                lines.append(f"⚠️ Couldn't park cash in {safe}: {str(e)[:120]}")
    return "\n".join(lines) if lines else None


def index_round(client, p, state, today):
    """Index plan, every round: hold only the target fund (SPYM, or SGOV in a market storm). Anything else is sold
    (never the same day it was bought); all cash buys whole shares of the target. Nothing happens when it's done."""
    target = config.SAFE_FUND if p.get("storm") else config.INDEX_FUND
    lines = []
    for x in client.positions():
        t = x["symbol"]
        if t == target or float(x["qty"]) <= 0:
            continue
        if state["bought"].get(t) == today:
            continue  # bought today: sold tomorrow (cash-account settlement)
        if state.get("index_warned", {}).get(t) == today:
            continue
        try:
            o = wait_filled(client, client.close(t))
        except AlpacaError as e:
            state.setdefault("index_warned", {})[t] = today
            lines.append(f"✋ Please SELL {t} yourself in the IB app ({str(e)[:120]}); the plan holds only {target}.")
            continue
        val, fill = float(x["market_value"]), _price(o)
        if fill:
            val = fill * abs(float(x["qty"]))
        state["sold"][t] = today
        why = ("market storm: moving to Treasury bills" if target == config.SAFE_FUND else
               f"index plan: moving into {target}")
        log("SELL", t, val, fill, why)
        lines.append(f"🔴 SELL {t} (~${val:,.2f})" + (f" at {fill:,.2f}" if fill else "") + f": {why}")
    cash = float(client.account()["cash"])
    price = getattr(client, "price", None)
    px = price(target) if callable(price) else None
    if cash - 1 >= (px or config.AUTO_MIN_BUY_USD) and state.get("index_buy_failed") != today:
        try:
            o = wait_filled(client, client.buy(target, round(cash - 1, 2)))
            state["bought"][target] = today
            fill = _price(o)
            log("BUY", target, cash - 1, fill, "index plan")
            lines.append(f"🟢 BUY {target} with ${cash - 1:,.2f}" + (f" at {fill:,.2f}" if fill else "")
                         + (": market storm, Treasury bills" if target == config.SAFE_FUND else
                            f": {target} (index plan)"))
        except AlpacaError as e:
            if "whole share" not in str(e):
                state["index_buy_failed"] = today
                lines.append(f"⚠️ Couldn't buy {target}: {str(e)[:150]}")
    return "\n".join(lines) if lines else None


def wide_queue(p):
    """Replacement choices: the plan's reserve, then every qualifying candidate (so the bot can find one that is
    actually rising today)."""
    seen, out = set(), []
    for x in (p.get("reserve") or []) + (p.get("deposit_candidates") or []):
        if x["ticker"] not in seen and x["ticker"] not in config.PARKING:
            seen.add(x["ticker"])
            out.append(x)
    return out


def day_change(symbol):
    """% change today vs yesterday's close (live), or None if unknown."""
    try:
        import yfinance as yf
        fi = yf.Ticker(symbol.replace(".", "-")).fast_info
        last, prev = fi["last_price"], fi["previous_close"]
        return (float(last) / float(prev) - 1) * 100 if last and prev else None
    except Exception:  # noqa: BLE001
        return None


def up_today(client, ticker):
    """(ok, change %): BUY_ONLY_UP_TODAY - a stock is bought only while it's above yesterday's close."""
    if not config.BUY_ONLY_UP_TODAY or ticker in config.PARKING:
        return True, None
    chg = (getattr(client, "day_change", None) or day_change)(ticker)
    return (chg is not None and chg > config.UP_TODAY_MIN_PCT), chg


def ny_time(now_iso):
    from zoneinfo import ZoneInfo
    try:
        return dt.datetime.fromisoformat(now_iso).astimezone(ZoneInfo("America/New_York"))
    except (TypeError, ValueError):
        return None


def due(state, key, now_iso):
    """True at most once every RETRY_MINUTES for `key` (records the time)."""
    now = ny_time(now_iso)
    last = ny_time(state.get(key))
    if now and last and (now - last).total_seconds() < config.RETRY_MINUTES * 60:
        return False
    state[key] = now_iso
    return True


def one_share_dollars(client, ticker, budget):
    """Whole shares only (IB): when a stock's budget is less than 1 share, the dollars for exactly 1 share if the
    cash covers it and it stays within MAX_POSITION_PCT of the account; else None. So a pick like a $250 stock
    isn't skipped just because the money freed for it was $160."""
    price = getattr(client, "price", None)
    px = price(ticker) if callable(price) else None
    if not px or px <= budget:
        return None
    acct = client.account()
    need = round(px * 1.01, 2)  # a little room for the price moving while the order fills
    if need <= (acct.get("cash") or 0) - 1 and px <= (acct.get("equity") or 0) * config.MAX_POSITION_PCT / 100:
        return need
    return None


def buy_one(client, state, today, queue, dollars, why_prefix, skip):
    """Buy the first stock in `queue` that works; returns (ticker, message) or (None, message)."""
    counts = collections.Counter(sectors.sector_of(x["symbol"]) for x in client.positions())
    down = []
    for b in queue:
        t = b["ticker"]
        if t in skip or sectors.avoided(t):  # avoid list (AI bubble): never bought, even from an older plan
            continue
        if sectors.over_limit(sectors.sector_of(t), counts[sectors.sector_of(t)] + 1):
            continue  # would put more than MAX_PER_SECTOR stocks in one sector
        ok, chg = up_today(client, t)
        if not ok:  # falling today (or no live price): don't buy into the drop
            down.append(f"{t} {chg:+.1f}%" if chg is not None else f"{t} ?")
            continue
        try:
            try:
                o = wait_filled(client, client.buy(t, dollars))
            except AlpacaError as e:
                one = one_share_dollars(client, t, dollars) if "whole share" in str(e) else None
                if not one:
                    raise
                dollars = one  # its budget doesn't reach 1 whole share, but the cash and the 35% cap allow one
                o = wait_filled(client, client.buy(t, dollars))
        except AlpacaError as e:
            skip.add(t)
            log("SKIP", t, dollars, None, f"buy refused: {e}")
            if "whole share" not in str(e):  # too expensive for whole shares: just try the next one quietly
                notify(f"⚠️ Couldn't buy {t} (${dollars:,.2f}): {str(e)[:150]}. Trying the next stock on the list.")
            continue
        state["bought"][t] = today
        state.setdefault("highs", {})[t] = _price(o) or 0  # the trailing stop starts from the purchase price
        skip.add(t)
        log("BUY", t, dollars, _price(o), f"{why_prefix}{b.get('reason', '')}")
        return t, f"🟢 BUY {t} ${dollars:,.2f}" + (f" at {_price(o):,.2f}" if _price(o) else "") + f" ({b.get('reason', '')[:120]})"
    if down:
        return None, ("none of the planned stocks is up today (" + ", ".join(down[:6]) + "); the money waits and "
                      f"the bot checks again every {config.RETRY_MINUTES} minutes")
    return None, "no stock from the plan could be bought (sector limit, recent sale or refused order)"


def execute(client=None):
    if paused():
        return "paused (monitor/autotrade/switch.json)"
    client = client or client_from_env()
    if client is None:
        return "off (no ALPACA_AUTO_KEY / ALPACA_AUTO_SECRET)"
    clock = client.clock()
    if not clock.get("is_open"):
        return "market closed"
    p = load_json(PLAN_FILE, None)
    if not p:
        return "no plan yet (made by the evening monitor run)"
    state = load_state()
    today = (clock.get("timestamp") or "")[:10] or dt.date.today().isoformat()
    if config.STRATEGY == "themes":
        m = themes_round(client, p, state, today)
        save_json(STATE_FILE, state)
        if m:
            notify(m)
        return m or "8-fund plan: nothing to do"
    if config.STRATEGY == "index":
        m = index_round(client, p, state, today)
        save_json(STATE_FILE, state)
        if m:
            notify(m)
        return m or "index plan: nothing to do"
    msgs = []
    max_order = None

    if state.get("executed") != p["id"]:
        age = (dt.date.fromisoformat(today) - dt.date.fromisoformat(p["asof"])).days
        if age > STALE_DAYS:
            msgs.append(f"Plan from {p['asof']} is too old to trade on; waiting for a fresh one.")
        else:
            positions = {x["symbol"]: x for x in client.positions()}
            proceeds = {}
            for s in p["sells"]:
                if s["ticker"] not in positions:
                    continue
                if state["bought"].get(s["ticker"]) == today:
                    continue  # never sell the same day it was bought
                try:
                    o = wait_filled(client, client.close(s["ticker"]))
                except AlpacaError as e:
                    msgs.append(f"✋ Please SELL {s['ticker']} yourself in the IB app: {e}. "
                                f"Reason: {s['reason'][:120]}")
                    continue
                state["sold"][s["ticker"]] = today
                val = float(positions[s["ticker"]]["market_value"])
                fill = _price(o)
                if fill:
                    val = fill * abs(float(positions[s["ticker"]]["qty"]))
                proceeds[s["ticker"]] = val
                log("SELL", s["ticker"], val, fill, s["reason"])
                msgs.append(f"🔴 SELL {s['ticker']} (~${val:,.2f})" + (f" at {fill:,.2f}" if fill else "")
                            + f": {s['reason'][:160]}")
            acct = client.account()
            equity, cash = float(acct["equity"]), float(acct["cash"])
            per, max_order = equity / config.AUTO_HOLDINGS, equity * MAX_ORDER_PCT / 100
            held_now = {x["symbol"] for x in client.positions()}
            skip = held_now | recently_sold(state, today)
            paired_need = sum(proceeds[b["replaces"]] for b in p["buys"] if b.get("replaces") in proceeds)
            fill_want = sum(per * b.get("size", 1.0) for b in p["buys"] if not b.get("replaces"))
            # if the cash can't cover every new stock at full size, shrink them all alike (keeps their proportions)
            scale = min(1.0, max(cash - 1 - paired_need, 0) / fill_want) if fill_want else 1.0
            for b in p["buys"]:
                paired = b.get("replaces")
                if paired and paired not in proceeds:
                    continue  # its sale didn't happen (already sold, or bought today): don't buy without the money
                want = proceeds[paired] if paired else per * b.get("size", 1.0) * scale
                dollars = round(min(want, max_order, equity * config.MAX_POSITION_PCT / 100, cash - 1), 2)
                if dollars < config.AUTO_MIN_BUY_USD:
                    if paired:
                        msgs.append(f"Not enough cash to buy {b['ticker']} (${dollars:,.2f} available).")
                    continue
                t, m = buy_one(client, state, today, [b] + wide_queue(p), dollars, "", skip)
                msgs.append(m)
                if t:
                    cash -= dollars
        state["executed"] = p["id"]

    # stop / target watch, every round while the market is open
    held = client.positions()
    names = {x["symbol"] for x in held}
    for x in held:
        t, price, avg = x["symbol"], float(x["current_price"]), float(x["avg_entry_price"])
        if state["bought"].get(t) == today or t in config.PARKING:
            continue  # bought today: no same-day sale; parking funds have no stop
        lv = p["stops"].get(t) or {}
        highs = state.setdefault("highs", {})
        highs[t] = max(highs.get(t, 0), price, lv.get("peak") or 0, avg if state["bought"].get(t) else 0)
        trail, rule = levels.stop_for(avg, highs[t])        # trails during the day too (profit ladder + lock)
        stop = max(lv.get("stop") or 0, trail)
        target = lv.get("target")
        hit = "stop" if price <= stop else "target" if target and price >= target else None
        if not hit:
            continue
        peak = highs.get(t, price)
        try:
            o = wait_filled(client, client.close(t))
        except AlpacaError as e:
            told = state.setdefault("manual_told", {})
            if told.get(t) != today:  # tell once a day, not every 2 minutes
                told[t] = today
                msgs.append(f"✋ {t} hit its stop ({price:,.2f} vs {stop:,.2f}). Please SELL it yourself in the IB app: {e}")
            continue
        state["sold"][t] = today
        highs.pop(t, None)
        names.discard(t)
        val = float(x["market_value"])
        why = (f"price {price:,.2f} reached its {'stop' if hit == 'stop' else 'target'} "
               f"{stop if hit == 'stop' else target:,.2f}"
               + (f" ({rule}; high {peak:,.2f})" if hit == "stop" else ""))
        log("SELL", t, val, _price(o), why)
        acct = client.account()
        equity, cash = float(acct["equity"]), float(acct["cash"])
        dollars = round(min(val, equity * MAX_ORDER_PCT / 100, cash - 1), 2)
        skip = names | recently_sold(state, today)
        queue = ([{"ticker": config.SAFE_FUND, "reason": "market storm: parked until the S&P 500 recovers"}]
                 if p.get("storm") else wide_queue(p))
        nt, m = buy_one(client, state, today, queue, dollars, f"replaces {t} ({hit} hit): ", skip - {config.SAFE_FUND}) \
            if dollars >= config.AUTO_MIN_BUY_USD else (None, "not enough cash to replace it")
        if nt:
            names.add(nt)
        msgs.append(f"{'🛑 STOP' if hit == 'stop' else '🎯 TARGET'} HIT: sold {t} (~${val:,.2f}), {why}. -> {m}")
    if (dt.date.fromisoformat(today) - dt.date.fromisoformat(p["asof"])).days <= STALE_DAYS:
        now_iso = clock.get("timestamp")
        m = invest_new_cash(client, p, state, today, now_iso)
        if m:
            msgs.append(m)
        m = deploy_parked(client, p, state, today, now_iso)
        if m:
            msgs.append(m)
        m = sweep_leftover(client, p, state, today, now_iso)
        if m:
            msgs.append(m)
    save_json(STATE_FILE, state)
    if msgs:
        acct = client.account()
        notify("\n".join(msgs) + f"\n\nAccount now ${float(acct['equity']):,.2f} (cash ${float(acct['cash']):,.2f}).")
    return "; ".join(msgs) or "nothing to do"


def pick_for_cash(p, held, blocked, n):
    """Up to n stocks from the plan's ranked list: new sectors first, then any; SPY if none qualifies."""
    held_sectors = {sectors.sector_of(t) for t in held}
    cands = [c for c in p.get("deposit_candidates") or [] if c["ticker"] not in held and c["ticker"] not in blocked]
    chosen, used = [], set(held_sectors)
    for c in cands:  # 1st pass: a sector the portfolio doesn't have yet
        if len(chosen) < n and c["sector"] not in used:
            chosen.append({**c, "why": f"new sector for you: {c['sector']}"})
            used.add(c["sector"])
    for c in cands:  # 2nd pass: still room -> strongest remaining, any sector
        if len(chosen) < n and c["ticker"] not in {x["ticker"] for x in chosen}:
            chosen.append({**c, "why": f"strongest left ({c['sector']}, already owned)"})
    if not chosen:
        fb = p.get("fallback") or config.SAFE_FUND
        chosen = [{"ticker": fb, "sector": sectors.sector_of(fb), "reason": "S&P 500 fund" if fb != config.SAFE_FUND else "T-bills",
                   "why": ("no stock qualifies today and the S&P 500 is in an uptrend, so it tracks the S&P 500"
                           if fb != config.SAFE_FUND else
                           "no stock qualifies today and the S&P 500 isn't in an uptrend, so it waits in "
                           "short-term Treasury bills (~4% a year)")}]
    return chosen


def invest_new_cash(client, p, state, today, now_iso=None):
    """New money (a deposit, or cash no planned trade used) is invested the same day, spreading across sectors."""
    acct = client.account()
    equity, cash = float(acct["equity"]), float(acct["cash"])
    if cash < config.DEPOSIT_MIN_USD:
        return None
    tries = state.setdefault("deposit_tries", {})
    if tries.get(today, 0) >= config.DEPOSIT_MAX_TRIES_PER_DAY or not due(state, "cash_try_at", now_iso):
        return None
    done = tries.get(today, 0)
    tries.clear()  # keep only today's count
    tries[today] = done + 1
    positions = client.positions()
    held = {x["symbol"] for x in positions}
    values = [float(x["market_value"]) for x in positions if float(x["market_value"]) > 0]
    size = sum(values) / len(values) if values else equity / config.AUTO_HOLDINGS
    n = max(1, min(config.DEPOSIT_MAX_STOCKS, round(cash / size) if size > 0 else 1))
    spend = cash - 1
    each = round(min(spend / n, equity * MAX_ORDER_PCT / 100), 2)
    if each < config.AUTO_MIN_BUY_USD:
        return None
    if p.get("storm"):
        amount = round(min(spend, equity * config.MAX_POSITION_PCT / 100 if held - {config.SAFE_FUND} else spend), 2)
        t, m = buy_one(client, state, today, [{"ticker": config.SAFE_FUND, "reason": "market storm"}], amount,
                       "new cash, market storm: ", set())
        return (f"💵 New cash ${cash:,.2f}: the market is in a storm (S&P 500 below its 200-day average), so it waits "
                f"in {config.SAFE_FUND} (Treasury bills, ~4% a year) until the market recovers.\n{m}") if t else None
    blocked = recently_sold(state, today) | {t for t, d in state["bought"].items() if d == today}
    # replacements the plan already chose for stocks you sold by hand come first
    planned = [{**b, "why": f"the plan's replacement for {b['replaces']}"} for b in p.get("buys") or []
               if b.get("replaces") and b["replaces"] not in held and b["ticker"] not in held
               and b["ticker"] not in blocked]
    picks = (planned + [c for c in pick_for_cash(p, held, blocked, n) if c["ticker"] not in
                        {x["ticker"] for x in planned}])[:max(n, len(planned))]
    total_size = sum(c.get("size", 1.0) for c in picks) or 1.0
    lines, skip = [], set(held) | blocked
    for c in picks:
        amount = round(min(spend * c.get("size", 1.0) / total_size, equity * MAX_ORDER_PCT / 100,
                           equity * config.MAX_POSITION_PCT / 100), 2)
        if amount < config.AUTO_MIN_BUY_USD:
            continue
        queue = [c] + [x for x in p.get("deposit_candidates") or [] if x["ticker"] != c["ticker"]]
        t, m = buy_one(client, state, today, queue, amount, "new cash: ", skip)
        if t:
            lines.append(f"{m} - {c['why']}")
    if not lines:
        return f"💵 Found ${cash:,.2f} of new cash but couldn't buy anything yet; I'll retry (max {config.DEPOSIT_MAX_TRIES_PER_DAY} times a day)."
    return (f"💵 New cash found: ${cash:,.2f}. Invested in {len(lines)} stock(s), spreading across sectors "
            "(steadier stocks get more, jumpy ones less) with the goal of beating the S&P 500:\n" + "\n".join(lines))


def deploy_parked(client, p, state, today, now_iso=None):
    """Money parked in SGOV goes back into stocks: when there's a free stock slot and the plan has strong stocks
    (score 80+, uptrend, not on the avoid list), sell just enough SGOV to buy them. Not in a market storm, at most
    once a day, and never SGOV bought today (selling it before the money that bought it settles would be a
    good-faith violation in a cash account)."""
    safe = config.SAFE_FUND
    if p.get("storm") or not config.DEPLOY_PARKED or state.get("deployed") == today \
            or state["bought"].get(safe) == today or not due(state, "deploy_try_at", now_iso):
        return None
    positions = client.positions()
    sg = [x for x in positions if x["symbol"] == safe and float(x["qty"]) >= 1]
    held = {x["symbol"] for x in positions}
    free = config.AUTO_HOLDINGS - len(held - config.PARKING)
    if not sg or free <= 0:
        return None
    blocked = recently_sold(state, today) | {t for t, d in state["bought"].items() if d == today}
    rising = {c["ticker"] for c in p.get("deposit_candidates") or [] if up_today(client, c["ticker"])[0]}
    blocked |= {c["ticker"] for c in p.get("deposit_candidates") or [] if c["ticker"] not in rising}
    picks = [c for c in pick_for_cash(p, held, blocked, min(free, config.DEPOSIT_MAX_STOCKS))
             if c["ticker"] not in config.PARKING]
    if not picks:
        return None  # nothing strong is rising right now: SGOV stays; checked again in 30 minutes
    state["deployed"] = today
    acct = client.account()
    equity, cash = float(acct["equity"]), float(acct["cash"])
    per = equity / config.AUTO_HOLDINGS
    plan_amounts = [(c, round(min(per * c.get("size", 1.0), equity * config.MAX_POSITION_PCT / 100,
                                  equity * MAX_ORDER_PCT / 100), 2)) for c in picks]
    need = sum(a for _, a in plan_amounts) - max(cash - 1, 0)
    lines = []
    if need > 0:
        px = float(sg[0]["current_price"]) or 1
        qty = min(int(float(sg[0]["qty"])), math.ceil(need / px))
        try:
            o = wait_filled(client, client.sell(safe, qty))
        except AlpacaError as e:
            return f"⚠️ Wanted to move parked {safe} money into stronger stocks but the sale failed: {str(e)[:150]}"
        log("SELL", safe, qty * px, _price(o), "parked money -> stronger stocks")
        lines.append(f"🔴 SELL {qty} {safe} (~${qty * px:,.2f}): parked money moves into stocks that are rising")
    skip = set(held) | blocked
    for c, amt in plan_amounts:
        cash = float(client.account()["cash"])
        amt = round(min(amt, cash - 1), 2)
        if amt < config.AUTO_MIN_BUY_USD:
            break
        queue = [c] + [x for x in p.get("deposit_candidates") or [] if x["ticker"] != c["ticker"]
                       and x["ticker"] not in config.PARKING]
        t, m = buy_one(client, state, today, queue, amt, "from parked money: ", skip)
        if t:
            lines.append(f"{m} - {c['why']}")
    if len(lines) <= (1 if need > 0 else 0):
        return ("\n".join(lines) + "\nCouldn't buy a stock with it right now; the cash goes back to the "
                "safe fund.") if lines else None
    return "💸 Parked money put to work (fair weather, free stock slot):\n" + "\n".join(lines)


def sweep_leftover(client, p, state, today, now_iso=None):
    """Cash left over after whole-share buys: into the S&P 500 fund (SPYM) when the S&P 500 is in an uptrend,
    otherwise into short-term Treasury bills (SGOV). Whole shares; less than one share's worth stays as cash."""
    fb = config.SAFE_FUND if p.get("storm") else (p.get("fallback") or config.SAFE_FUND)
    cash = float(client.account()["cash"])
    if cash < config.AUTO_MIN_BUY_USD:
        return None
    t_ny = ny_time(now_iso)
    if config.BUY_ONLY_UP_TODAY and not p.get("storm") and t_ny and t_ny.strftime("%H:%M") < config.PARK_AFTER_ET:
        return None  # keep the cash ready during the day, in case a strong stock starts rising
    if fb == config.PARK_FUND and config.BUY_ONLY_UP_TODAY:
        chg = (getattr(client, "day_change", None) or day_change)(config.INDEX_TICKER)
        if chg is None or chg <= 0:
            fb = config.SAFE_FUND  # the S&P 500 is falling today: park in T-bills instead
    t, m = buy_one(client, state, today, [{"ticker": fb, "reason": "leftover cash"}], round(cash - 1, 2),
                   "leftover cash: ", set())
    if not t:
        return None
    where = "the S&P 500 (SPYM)" if fb == config.PARK_FUND else "short-term Treasury bills (SGOV)"
    return f"🧺 Leftover cash put to work in {where}: {m}"


def main(argv=None):
    cmd = (argv or sys.argv[1:] or ["execute"])[0]
    if cmd == "execute":
        try:
            print("Autopilot:", execute())
        except Exception as e:  # noqa: BLE001 - never break the bot loop
            print(f"Autopilot error (will retry next round): {e}")
    elif cmd == "status":
        print(json.dumps({"paused": paused(), "plan": load_json(PLAN_FILE, None), "state": load_state()}, indent=1))


if __name__ == "__main__":
    main()
