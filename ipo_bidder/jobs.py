"""Scheduled jobs: run (closing-day decision, two passes), remind (mandate reminders + phone ring), allotment,
sell (listing day), snapshot (subscription log), iplog."""
import logging
from datetime import date, time, timedelta

import requests

from .net import session

from . import subs as S
from .planner import bday_add, chance_from_sub, plan, score
from .state import now_ist

log = logging.getLogger(__name__)
DEAD = {"application_deleted", "ipo_not_allotted"}


def _d(s):
    try:
        return date.fromisoformat(str(s)[:10]) if s else None
    except ValueError:
        return None


def _rs(x) -> str:
    return f"₹{x:,.0f}"


def _num(v):
    try:
        return float(str(v).rstrip("xX")) if v not in (None, "") else None
    except ValueError:
        return None


def _safe(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as e:  # noqa
        log.exception("%s failed", getattr(fn, "__name__", fn))
        return None


class Context:
    def __init__(self, cfg, upx, tg, state, live: bool, caller=None):
        self.cfg, self.upx, self.tg, self.state, self.live, self.caller = cfg, upx, tg, state, live, caller
        self.warning = None

    @property
    def s(self):
        return self.cfg["strategy"]


def _ring(ctx: Context, text: str) -> None:
    """Phone ring for something that needs action today. A failed call must never break the job."""
    if ctx.live and ctx.caller is not None:
        _safe(ctx.caller.ring, text)


# ---------------------------------------------------------------- closing day
def build_universe(ctx: Context, today: date, horizon_days=14) -> list:
    """Open + upcoming main-board IPOs closing within the horizon, with Upstox details and subscription figures."""
    ipos = ctx.upx.list_ipos("open", "regular") + ctx.upx.list_ipos("upcoming", "regular")  # errors propagate
    universe = [i for i in ipos if _d(i.get("bidding_end_date")) and today <= _d(i["bidding_end_date"]) <= today + timedelta(days=horizon_days)]
    nse = (_safe(S.fetch_nse) or {}) if universe else {}
    chit = (_safe(S.fetch_chittorgarh, today.year) or []) if universe else []
    infos = []
    for i in universe:
        d = _safe(ctx.upx.ipo_details, i["id"]) or {}
        name = d.get("name") or i.get("name") or i["id"]
        price = d.get("cut_off_price") or d.get("maximum_price") or i.get("maximum_price")
        lot = d.get("lot_size") or d.get("minimum_quantity")
        tl = d.get("timeline") or {}
        close = _d(d.get("bidding_end_date") or i.get("bidding_end_date"))
        info = {
            "id": i["id"], "name": name, "symbol": (i.get("symbol") or d.get("symbol") or "").upper(), "isin": d.get("isin"),
            "price": float(price) if price else None, "lot": int(lot) if lot else None, "close": close,
            "allot": _d(tl.get("allotment_date")) or bday_add(close, 1),
            "refund": _d(tl.get("refund_initiation_date")) or bday_add(close, 2),
            "listing": _d(tl.get("listing_date")) or bday_add(close, 3),
            "daily_end_time": d.get("daily_end_time"), "status": i.get("status"), "is_today": close == today,
        }
        info["amount"] = (info["lot"] or 0) * (info["price"] or 0) * ctx.s.get("lots", 1)
        # backstop: Upstox has mislabelled upcoming SME issues as regular; a main-board lot costs ~₹15k
        info["likely_sme"] = (i.get("issue_type") or d.get("issue_type")) == "sme" or info["amount"] > 50000
        sub = S.subscription_for(info["symbol"], name, close, nse, chit)
        info["sub"] = sub
        info["qib_sub"] = sub["qib"] if sub else None
        info["retail_sub"] = sub["retail"] if sub else None
        totals = [t for t in ((sub or {}).get("total"), _num(i.get("total_subscription"))) if t is not None]
        info["total_sub"] = max(totals) if totals else None
        basis = info["retail_sub"] if info["retail_sub"] is not None else info["total_sub"]
        info["chance"] = chance_from_sub(basis, ctx.s["default_chance"])
        infos.append(info)
    return infos


def _ipo_index(ctx: Context) -> dict:
    """symbol -> IPO list item, for open/closed main-board IPOs (best effort)."""
    idx = {}
    for st in ("open", "closed"):
        for i in _safe(ctx.upx.list_ipos, st, "regular") or []:
            if i.get("symbol"):
                idx[i["symbol"].upper()] = i
    return idx


def order_meta(ctx: Context, o: dict, index: dict) -> dict:
    """Map an Upstox IPO application to its IPO. Upstox's order `id` is NOT the IPO id, so match on our own
    record of the order number first, then on the stock symbol."""
    sym = (o.get("symbol") or "").upper()
    for a in ctx.state.applications().values():
        if a.get("order_id") and a["order_id"] == o.get("order_id"):
            return {"id": a["id"], "symbol": (a.get("symbol") or sym).upper(), "isin": a.get("isin"), "name": a.get("name"),
                    "close": _d(a.get("close")), "refund": _d(a.get("refund")), "listing": _d(a.get("listing"))}
    ipo = index.get(sym)
    d = (_safe(ctx.upx.ipo_details, ipo["id"]) or {}) if ipo else {}
    tl = d.get("timeline") or {}
    return {"id": ipo["id"] if ipo else None, "symbol": sym, "isin": d.get("isin"), "name": d.get("name") or sym,
            "close": _d(d.get("bidding_end_date")), "refund": _d(tl.get("refund_initiation_date")),
            "listing": _d(tl.get("listing_date"))}


def _holding_for(holdings: list, meta: dict):
    return next((h for h in holdings if (h.get("quantity") or 0) > 0 and (
        (meta.get("isin") and h.get("isin") == meta["isin"]) or
        (meta.get("symbol") and (h.get("trading_symbol") or h.get("tradingsymbol") or "").upper() == meta["symbol"]))), None)


def committed_funds(ctx: Context, today: date, details_cache: dict) -> tuple:
    """Returns (applied_ids, locked) where locked = [(amount, release_date)] from Upstox + dry-run records."""
    orders = ctx.upx.ipo_orders()  # errors propagate: never guess an empty order book
    holdings = None
    index = _ipo_index(ctx)
    applied_ids, locked = set(), []
    for o in orders:
        st = o.get("status") or ""
        if st in DEAD:
            continue
        meta = order_meta(ctx, o, index)
        applied_ids.update(k for k in (meta["id"], "SYM:" + meta["symbol"] if meta["symbol"] else None) if k)
        amt = float(o.get("upi_amount_blocked") or 0) or sum(float(b.get("amount") or 0) for b in o.get("bids") or [])
        close = meta["close"]
        refund = meta["refund"] or (bday_add(close, 2) if close else today + timedelta(days=3))
        if st == "ipo_allotted" or o.get("order_status") == "allotted":
            if holdings is None:
                holdings = ctx.upx.holdings()  # errors propagate
            if not _holding_for(holdings, meta):
                continue  # already sold: proceeds assumed back in the account
            locked.append((amt, date.max))
        else:
            if o.get("payment_status") != "mandate_accepted" and close and today > close:
                continue  # mandate never approved; application lapsed
            if today > refund:
                continue
            locked.append((amt, refund))
    if not ctx.live:  # make dry-run budgets behave like live ones
        for a in ctx.state.applications().values():
            if a.get("mode") == "dry-run" and a["id"] not in applied_ids and _d(a["refund"]) and _d(a["refund"]) >= today:
                locked.append((a["amount"], _d(a["refund"])))
                applied_ids.add(a["id"])
    return applied_ids, locked


def job_run(ctx: Context, recheck: bool = False) -> str:
    """Closing-day decision on institutional (QIB) demand. Two passes a day: the first (~3:05 PM) applies to
    everything already over the bar, leaving two hours to approve the mandate; the recheck (~4:05 PM, after
    institutional bidding has ended) picks up IPOs that crossed the bar in the last hour."""
    s, now = ctx.s, now_ist()
    today = now.date()
    infos = build_universe(ctx, today)
    if recheck and not any(x["is_today"] for x in infos):
        return "recheck: no main-board IPO closes today"
    ctx.warning = None
    try:
        applied_ids, locked = committed_funds(ctx, today, {})
    except Exception as e:  # noqa: BLE001
        log.exception("could not read existing applications/holdings")
        applied_ids, locked = set(), []
        ctx.warning = (f"⚠️ Couldn't read your Upstox applications/holdings ({type(e).__name__}: {str(e)[:120]}). "
                       "Funds and duplicates can't be checked, so NOTHING is applied today. "
                       "Apply manually if you want any of the IPOs below.")
    locked_on = lambda d: sum(a for a, rel in locked if rel >= d)  # noqa: E731
    bar = s["qib_threshold"]
    cands = []
    for x in infos:
        x["decision"] = None
        if x.get("likely_sme"):
            x["decision"] = "skipped: SME / lot far above main-board size"
        elif x["id"] in applied_ids or (x["symbol"] and "SYM:" + x["symbol"].upper() in applied_ids):
            x["decision"] = "already applied"
        elif not x["is_today"]:
            pass  # decided on its closing day, once the institutional book is in
        elif not x["price"] or not x["lot"]:
            x["decision"] = "Upstox has no price for it, apply manually if you want it"
        elif x["qib_sub"] is None:
            x["decision"] = "no institutional (QIB) figure available, check it and apply manually if you want it"
        elif x["qib_sub"] < bar:
            x["decision"] = f"below the {bar:g}x bar"
        else:
            x["score"] = score(x["qib_sub"], x["chance"])
            cands.append({"day": x["close"], "refund": x["refund"], "amount": x["amount"], "score": x["score"], "info": x})
    picks = plan(today, cands, locked_on, s["budget"])
    picked = {c["info"]["id"] for c in picks}
    for c in cands:
        if c["info"]["id"] not in picked:
            c["info"]["decision"] = "skipped: not enough free budget"
    too_late = now.time() > time.fromisoformat(s.get("apply_deadline", "16:30"))
    applied, failed = [], []
    for c in picks:
        x = c["info"]
        if too_late:
            x["decision"] = "NOT applied: past the apply deadline, apply manually"
            failed.append(x)
            continue
        if ctx.warning:
            x["decision"] = "NOT applied: Upstox order book unreadable (see warning), apply manually"
            failed.append(x)
            continue
        qty = x["lot"] * s.get("lots", 1)
        order_id = None
        if ctx.live:
            try:
                res = ctx.upx.apply_ipo(x["id"], ctx.cfg["secrets"]["UPSTOX_UPI"], qty, x["price"])
                order_id = (res or {}).get("order_id")
                x["decision"] = f"APPLIED (order {order_id})"
            except Exception as e:  # noqa
                log.exception("apply failed for %s", x["id"])
                x["decision"] = f"APPLY FAILED: {e}"
                failed.append(x)
                continue
        else:
            x["decision"] = "DRY-RUN: would apply"
        ctx.state.save_application({"key": x["id"], "id": x["id"], "name": x["name"], "symbol": x["symbol"], "isin": x["isin"],
                                    "order_id": order_id, "amount": x["amount"], "qty": qty, "price": x["price"],
                                    "applied_on": today, "close": x["close"], "refund": x["refund"], "listing": x["listing"],
                                    "allot": x["allot"], "qib_sub": x["qib_sub"], "retail_sub": x["retail_sub"],
                                    "mode": "live" if ctx.live else "dry-run", "status": "applied"})
        applied.append(x)
    ctx.state.append("decisions.jsonl", {"today": today, "live": ctx.live, "recheck": recheck, "locked": locked_on(today),
                                         "ipos": infos})
    undecided = [x for x in infos if x["is_today"] and not x.get("likely_sme") and x["decision"] != "already applied"]
    if recheck and not undecided:
        return "recheck: nothing new, today's IPOs were handled in the first pass"
    msg = format_run(ctx, today, now, infos, applied, locked_on(today), recheck)
    no_data = any(str(x["decision"]).startswith(("no institutional", "Upstox has no price")) for x in undecided)
    ctx.tg.send(msg, silent=recheck and not (applied or failed or no_data))  # a plain "still below the bar" stays quiet
    if applied:
        _ring(ctx, f"IPO alert. Approve the UPI request for {_names(applied)} before 5 PM.")
    elif failed:
        _ring(ctx, f"IPO alert. {_names(failed)} qualified but was not applied. Check Telegram and apply yourself before 5 PM.")
    return msg


def _names(xs) -> str:
    return " and ".join(x["name"].removesuffix(" IPO") for x in xs)


def format_run(ctx, today, now, infos, applied, locked_today, recheck=False) -> str:
    s = ctx.s
    head = (f"IPO bidder · {'final check · ' if recheck else ''}{now.strftime('%a %d %b %H:%M')} · "
            f"{'LIVE' if ctx.live else 'DRY-RUN'}\n")
    if getattr(ctx, "warning", None):
        head += f"Budget {_rs(s['budget'])} · locked: unknown"
    else:
        head += f"Budget {_rs(s['budget'])} · locked {_rs(locked_today)} · free {_rs(s['budget'] - locked_today)}"
    todays = [x for x in infos if x["is_today"]]
    later = [x for x in infos if not x["is_today"] and not x.get("likely_sme")]
    lines = [head] + ([getattr(ctx, "warning")] if getattr(ctx, "warning", None) else [])
    if applied:
        lines.append("\nAPPLIED — approve the UPI request by 5:00 PM:" if ctx.live else "\nWOULD APPLY (dry-run):")
        for x in applied:
            lines.append(f"• {x['name']} — {_subline(x, today)} · {x['lot']} sh @ ₹{x['price']:g} = {_rs(x['amount'])} · {x['decision']}")
    earlier = [x for x in todays if x["decision"] == "already applied"]
    if earlier:
        lines.append("\nClosing today, already applied: " + ", ".join(x["name"] for x in earlier))
    others = [x for x in todays if x not in applied and x not in earlier]
    if others:
        lines.append("\nClosing today, not applied:")
        for x in others:
            lines.append(f"• {x['name']} — {_subline(x, today)} · {x['decision']}")
        if not recheck and now.time() < time(16, 0) and \
                any(str(x["decision"]).startswith(("below", "no institutional")) for x in others):
            lines.append("I'll check these again just after 4 PM, when institutional bidding has ended.")
    if not todays:
        lines.append("No main-board IPO closes today.")
    if later:
        lines.append("\nClosing later (decided on the closing day):")
        for x in sorted(later, key=lambda x: x["close"]):
            lot = f"{_rs(x['amount'])}/lot" if x["amount"] else "price band not announced"
            sub = f" · {_subline(x, today)}" if x["sub"] else ""
            note = f" · {x['decision']}" if x["decision"] else ""
            lines.append(f"• {x['name']} ({x['close'].strftime('%a %d')}) — {lot}{sub}{note}")
    lines.append(f"\nRule: apply when institutional (QIB) demand reaches {s['qib_threshold']:g}x on the closing day.")
    return "\n".join(lines)


def _x(v):
    return f"{v:.1f}x" if v is not None else "n/a"


def _subline(x, today) -> str:
    sub = x.get("sub")
    if not sub:
        return "subscription figures n/a" + (f" (total {_x(x['total_sub'])} per Upstox)" if x.get("total_sub") is not None else "")
    t = sub.get("as_on")
    when = "" if not t else f" (as of {t.strftime('%-I:%M %p') if t.date() == today else t.strftime('%d %b %-I:%M %p')})"
    return f"QIB {_x(sub['qib'])} · retail {_x(sub['retail'])} · total {_x(sub['total'])}{when}"


# ---------------------------------------------------------------- reminders
def allotment_state(o: dict):
    """'yes', 'no', 'other:<status>' (an allotment-looking status we don't recognise) or None (not decided yet).
    Deliberately tolerant: Upstox's documented status names have been wrong before."""
    st = (o.get("status") or "").lower()
    ost = (o.get("order_status") or "").lower()
    units = o.get("units_allotted")
    if st in ("ipo_not_allotted", "not_allotted") or ost == "not_allotted":
        return "no"
    if st in ("ipo_allotted", "allotted") or ost == "allotted" or (isinstance(units, (int, float)) and units > 0):
        return "yes"
    if "allot" in st and "await" not in st:
        return "other:" + st
    return None


def allotment_news(ctx: Context, orders: list, notified: dict, today: date) -> list:
    """One line per application whose allotment result is new since we last told you."""
    news, index = [], None
    for o in orders:
        state = allotment_state(o)
        key = f"{o.get('order_id')}:allotment"
        if state is None or key in notified:
            continue
        notified[key] = now_ist().isoformat(timespec="minutes")  # when Upstox first showed the result
        sym = o.get("symbol") or o.get("id")
        amt = float(o.get("upi_amount_blocked") or 0) or sum(float(b.get("amount") or 0) for b in o.get("bids") or [])
        if state == "yes":
            if index is None:
                index = _ipo_index(ctx)
            meta = order_meta(ctx, o, index)
            when = meta["listing"].strftime("%a %d %b") if meta["listing"] else "in ~2 working days"
            how = "I'll sell it automatically" if ctx.cfg.get("sell", {}).get("enabled") else \
                "I'll remind you that morning to sell it in the Upstox app"
            news.append(f"🎉 ALLOTTED {sym}: {o.get('units_allotted')} shares ({_rs(amt)}). Lists {when}; {how}.")
        elif state == "no":
            news.append(f"• Not allotted {sym}. {_rs(amt)} gets unblocked in your bank, usually within a day.")
        else:
            news.append(f"• {sym}: Upstox status changed to '{state[6:]}'. Check the Upstox app for the allotment result.")
    return news


def _window_start(a: dict) -> date:
    """First day to poll for an allotment: the day after the IPO closes (T+1). Upstox's own allotment date
    has been later than the real one, so it only serves as a fallback."""
    close = _d(a.get("close"))
    if close:
        return close + timedelta(days=1)
    allot = _d(a.get("allot"))
    return allot - timedelta(days=1) if allot else date.max


def job_allotment(ctx: Context) -> str:
    """Runs hourly 9 AM-9 PM. Calls Upstox only while one of our applications is in its allotment window and
    still has no announced result; registrars publish late at night and Upstox catches up around midday."""
    now = now_ist()
    today = now.date()
    notified = ctx.state.read("notified.json", {})
    waiting = [a for a in ctx.state.applications().values()
               if a.get("mode") == "live" and a.get("order_id") and f"{a['order_id']}:allotment" not in notified
               and _window_start(a) <= today <= (_d(a.get("allot")) or _window_start(a)) + timedelta(days=5)]
    if not waiting:
        return "nothing awaiting allotment"
    news = allotment_news(ctx, ctx.upx.ipo_orders(), notified, today)
    if news:
        ctx.state.write("notified.json", notified)
        ctx.tg.send("Allotment results:\n" + "\n".join(news), silent=not (7 <= now.hour < 23))
    return "\n".join(news) or f"no result yet for {', '.join(a.get('symbol') or a['id'] for a in waiting)}"


def job_remind(ctx: Context) -> str:
    """Every 10 minutes from 3:15 to 4:55 PM. While one of our applications still shows an unapproved mandate:
    a Telegram reminder plus a phone ring. Confirms each approval once, then goes quiet. Calls Upstox only
    while something is waiting."""
    today = now_ist().date()
    notified = ctx.state.read("notified.json", {})
    waiting = [a for a in ctx.state.applications().values()
               if a.get("mode") == "live" and a.get("order_id") and f"{a['order_id']}:mandate" not in notified
               and _d(a.get("close")) and _d(a["close"]) >= today]
    if not waiting:
        return "no mandate waiting"
    orders = {o.get("order_id"): o for o in ctx.upx.ipo_orders()}  # errors propagate -> crash alert on Telegram
    pending, approved, seen = [], [], len(notified)
    for a in waiting:
        o = orders.get(a["order_id"])
        if o is None:
            log.warning("order %s (%s) is not in Upstox's list; not reminding", a["order_id"], a.get("symbol"))
            continue
        key = f"{a['order_id']}:mandate"
        amt = float(o.get("upi_amount_blocked") or 0) or sum(float(b.get("amount") or 0) for b in o.get("bids") or [])
        if o.get("status") in DEAD:
            notified[key] = f"{today} (application cancelled)"
        elif o.get("payment_status") == "mandate_accepted":
            notified[key] = str(today)
            approved.append(f"• ✓ {a.get('name') or a.get('symbol')} — {_rs(amt or a['amount'])} blocked · order {a['order_id']}")
        else:
            odd = "" if o.get("status") == "awaiting_mandate" else f" · Upstox status: {o.get('status')}"
            pending.append((a, f"• {a.get('name') or a.get('symbol')} — {_rs(amt or a['amount'])} · order {a['order_id']}{odd}"))
    if len(notified) != seen:
        ctx.state.write("notified.json", notified)
    lines = []
    if pending:
        last_day = min(_d(a["close"]) for a, _ in pending)
        when = "today" if last_day == today else last_day.strftime("%a %d %b")
        lines.append(f"REMINDER — approve the UPI request in your UPI app (deadline 5:00 PM {when}):")
        lines.extend(line for _, line in pending)
    if approved:
        lines.append(("\n" if lines else "") + "Mandate approved:")
        lines.extend(approved)
    msg = "\n".join(lines)
    if msg:
        ctx.tg.send(msg)
    if pending:
        _ring(ctx, f"IPO alert. The UPI request for {_names([a for a, _ in pending])} is still not approved. "
                   "Approve it before 5 PM.")
    return msg or "no mandate waiting"


# ---------------------------------------------------------------- subscription log
def job_snapshot(ctx: Context) -> str:
    """Logs each closing-day IPO's subscription figures through the day into state/sub_history.jsonl, from both
    sources, so the bars for the 3 PM and 4 PM passes can be tuned on real intraday numbers (no public history
    of these exists). No Upstox, no Telegram, and after the first check nothing at all on days without a closing."""
    today = now_ist().date()
    day = ctx.state.read("snapshot_day.json", {})
    if day.get("date") == str(today) and not day.get("closing"):
        return "no main-board IPO closes today"
    nse = _safe(S.fetch_nse)
    chit = _safe(S.fetch_chittorgarh, today.year) or []
    if nse is None and not chit:
        return "subscription sources unreachable"
    rows = {}
    for r in (nse or {}).values():
        if r["close_date"] == today:
            rows[r["symbol"]] = {"symbol": r["symbol"], "name": r["name"], "nse": {k: r[k] for k in S.FIELDS}}
    for r in chit:
        if r["close_date"] != today:
            continue
        hit = rows.get(r["symbol"]) if r["symbol"] else None
        if hit is None:
            hit, _ = S.best_match(r["name"], list(rows.values()))
        if hit is None:
            hit = rows.setdefault("name:" + r["name"], {"symbol": r["symbol"], "name": r["name"]})
        hit["chittorgarh"] = {k: r[k] for k in S.FIELDS}
    ctx.state.write("snapshot_day.json", {"date": str(today), "closing": sorted(v["name"] for v in rows.values())})
    for v in rows.values():
        ctx.state.append("sub_history.jsonl", v)
    if not rows:
        return "no main-board IPO closes today"
    return "logged: " + "; ".join(
        f"{v['name']} QIB {_x(max((v[k]['qib'] for k in ('nse', 'chittorgarh') if k in v and v[k]['qib'] is not None), default=None))}"
        for v in rows.values())


# ---------------------------------------------------------------- listing day
def job_sell(ctx: Context) -> str:
    sell_cfg = ctx.cfg.get("sell", {})
    today = now_ist().date()
    # nothing of ours lists in the sell window -> don't even log in to Upstox
    ours = [a for a in ctx.state.applications().values() if a.get("mode") == "live" and _d(a.get("listing"))]
    if not any(_d(a["listing"]) <= today <= _d(a["listing"]) + timedelta(days=3) for a in ours):
        return "nothing of ours lists today"
    orders = [o for o in ctx.upx.ipo_orders() if o.get("status") == "ipo_allotted" or o.get("order_status") == "allotted"]
    if not orders:
        return "no allotments"
    holdings = ctx.upx.holdings()
    sold = ctx.state.read("sells.json", {})
    lines = []
    index = _ipo_index(ctx)
    for o in orders:
        if o.get("order_id") in sold:
            continue
        meta = order_meta(ctx, o, index)
        listing = meta["listing"]
        if not listing or not (listing <= today <= listing + timedelta(days=3)):
            continue
        h = _holding_for(holdings, meta)
        name = meta["name"] or o.get("symbol")
        if not h:
            lines.append(f"• {name}: allotted but shares not in holdings yet; will retry.")
            continue
        qty = min(int(h["quantity"]), int(o.get("units_allotted") or h["quantity"]))
        issue = float(((o.get("bids") or [{}])[0]).get("price") or 0)  # price we bid = issue price at cut-off
        ltp = float(h.get("last_price") or 0)
        if sell_cfg.get("policy", "always") == "only_if_gain" and issue and ltp < issue:
            lines.append(f"• {name}: trading at ₹{ltp:g} below issue ₹{issue:g}; policy is only_if_gain, holding. Sell manually if you prefer.")
            continue
        if not (ctx.live and sell_cfg.get("enabled")):
            lines.append(f"• {name}: {qty} shares listed, LTP ₹{ltp:g} vs issue ₹{issue:g}. Auto-sell is off: sell manually in the Upstox app.")
            continue
        exp_ip = sell_cfg.get("expected_public_ip")
        if exp_ip:
            cur = public_ip()
            if cur != exp_ip:
                lines.append(f"• {name}: public IP is {cur}, not the registered {exp_ip}. Sell manually and update the IP at Upstox.")
                continue
        try:
            res = ctx.upx.sell_market(h["instrument_token"], qty)
            oid = (res or {}).get("order_ids") or (res or {}).get("order_id")
            sold[o["order_id"]] = {"date": str(today), "qty": qty, "sell_order": oid, "ltp_at_order": ltp, "issue": issue}
            ctx.state.write("sells.json", sold)
            est = (ltp - issue) * qty
            lines.append(f"• SOLD {name}: {qty} shares at market (LTP ₹{ltp:g}, issue ₹{issue:g}, est. gain {_rs(est)}). Order {oid}")
        except Exception as e:  # noqa
            log.exception("sell failed")
            lines.append(f"• {name}: SELL FAILED ({e}). Sell manually in the Upstox app.")
    msg = "\n".join(["Listing day:"] + lines) if lines else ""
    if msg:
        ctx.tg.send(msg)
    return msg or "nothing listing today"


# ---------------------------------------------------------------- public IP log
def public_ip() -> str | None:
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"):
        try:
            return session.get(url, timeout=10).text.strip()
        except requests.RequestException:
            continue
    return None


def job_iplog(ctx: Context) -> str:
    ip = public_ip()
    hist = ctx.state.read_jsonl("ip_log.jsonl")
    last = hist[-1]["ip"] if hist else None
    ctx.state.append("ip_log.jsonl", {"ip": ip})
    if last and ip and ip != last and ctx.cfg.get("sell", {}).get("enabled"):  # only matters for auto-sell
        ctx.tg.send(f"Public IP changed: {last} → {ip}. If auto-sell is registered with Upstox, update the static IP there.")
    return f"public ip {ip} (previous {last})"
