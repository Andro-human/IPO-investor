"""CLI entry point: python -m ipo_bidder <command>"""
import argparse
import logging
import sys

from . import subs as S
from .config import load_config, missing_secrets
from .jobs import (Context, job_allotment, job_iplog, job_remind, job_run, job_sell, job_snapshot, public_ip)
from .notify import Caller, Telegram
from .state import State, now_ist
from .upstox import Upstox


def make_ctx(cfg, live_override=None) -> Context:
    state = State(cfg["_state_dir"])
    sec = cfg["secrets"]
    upx = Upstox(sec["UPSTOX_API_KEY"], sec["UPSTOX_TOTP_SECRET"], sec["UPSTOX_PIN"], state)
    tg = Telegram(sec["TELEGRAM_BOT_TOKEN"], sec.get("TELEGRAM_CHAT_ID") or cfg.get("telegram", {}).get("chat_id", ""))
    live = cfg["general"].get("mode") == "live" if live_override is None else live_override
    return Context(cfg, upx, tg, state, live, Caller(sec.get("CALLMEBOT_USER", "")))


def cmd_subs(cfg, args):
    """Subscription figures for the main-board IPOs open now, from both sources."""
    nse = S.fetch_nse()
    chit = S.fetch_chittorgarh(now_ist().year)
    print(f"{'IPO':<34} {'closes':<10} {'source':<12} {'QIB':>8} {'NII':>8} {'retail':>8} {'total':>8}  as of")
    for r in sorted(nse.values(), key=lambda r: str(r["close_date"])):
        both = S.subscription_for(r["symbol"], r["name"], r["close_date"], nse, chit)
        for src, v in (both or {}).get("sources", {}).items():
            cells = " ".join(f"{v[k]:>8.2f}" if v[k] is not None else f"{'n/a':>8}" for k in ("qib", "nii", "retail", "total"))
            print(f"{r['name'][:34]:<34} {str(r['close_date']):<10} {src:<12} {cells}  {v['as_on']:%d %b %H:%M}" if v["as_on"]
                  else f"{r['name'][:34]:<34} {str(r['close_date']):<10} {src:<12} {cells}  n/a")
    if not nse:
        print("no main-board IPO is open on NSE right now")


def cmd_test_auth(cfg, args):
    ctx = make_ctx(cfg)
    p = ctx.upx.profile()
    print(f"OK: {p.get('user_name')} ({p.get('user_id')}) · ddpi={p.get('ddpi')} · active={p.get('is_active')} · products={p.get('products')}")
    print(f"open main-board IPOs visible via API: {len(ctx.upx.list_ipos('open', 'regular'))}")


def cmd_chat_id(cfg, args):
    tg = Telegram(cfg["secrets"]["TELEGRAM_BOT_TOKEN"], "")
    ids = tg.get_chat_ids()
    if not ids:
        print("No messages yet. Send any message to your bot in Telegram, then rerun.")
    for cid, who in ids:
        print(f"chat_id = {cid}   ({who})  -> put TELEGRAM_CHAT_ID={cid} in .env")


def cmd_status(cfg, args):
    ctx = make_ctx(cfg)
    apps = ctx.state.applications()
    print(f"mode: {'LIVE' if ctx.live else 'DRY-RUN'} · state dir: {ctx.state.dir}")
    print(f"recorded applications: {len(apps)}")
    for a in sorted(apps.values(), key=lambda a: str(a["applied_on"])):
        why = f"QIB {a['qib_sub']:.1f}x" if a.get("qib_sub") is not None else f"gmp {a.get('gmp_pct')}%"
        print(f"  {a['applied_on']} {a['name'][:30]:<30} {a['mode']:<7} ₹{a['amount']:,.0f} {why} order {a.get('order_id')}")
    if args.upstox:
        for o in ctx.upx.ipo_orders():
            print(f"  upstox: {o.get('symbol'):<12} {o.get('status'):<20} {o.get('payment_status'):<16} blocked ₹{o.get('upi_amount_blocked')} allotted {o.get('units_allotted')}")


def cmd_ring_test(cfg, args):
    caller = Caller(cfg["secrets"].get("CALLMEBOT_USER", ""))
    ok = caller.ring("This is a test call from your IPO bidder.")
    print(("your phone should be ringing on Telegram" if ok else "the call was NOT placed") + f"\nCallMeBot said: {caller.last}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ipo_bidder")
    ap.add_argument("--config", help="path to config.toml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("subs", help="show live subscription figures from NSE and chittorgarh (no Upstox needed)")
    sub.add_parser("test-auth", help="log in to Upstox via TOTP and print the profile")
    sub.add_parser("chat-id", help="discover your Telegram chat id")
    p = sub.add_parser("run", help="closing-day decision (3:05 PM; with --recheck at 4:05 PM)")
    p.add_argument("--live", action="store_true", help="force live even if config says dry-run")
    p.add_argument("--dry-run", action="store_true", help="force dry-run")
    p.add_argument("--recheck", action="store_true", help="second pass: only acts and reports if an IPO closing today is still undecided")
    sub.add_parser("remind", help="mandate reminder + phone ring until approved (every 10 min, 3:15-4:55 PM)")
    sub.add_parser("sell", help="listing-day sell job (10:01 AM)")
    sub.add_parser("allotment", help="allotment-result check (hourly 9 AM-9 PM while a result is pending)")
    sub.add_parser("snapshot", help="log closing-day subscription figures (no Upstox, no Telegram)")
    sub.add_parser("iplog", help="log the public IP, alert on change")
    sub.add_parser("ip", help="print the public IP")
    sub.add_parser("status", help="show recorded applications").add_argument("--upstox", action="store_true")
    sub.add_parser("notify-test", help="send a test Telegram message")
    sub.add_parser("ring-test", help="ring your phone through CallMeBot")
    sub.add_parser("notify", help="send an arbitrary Telegram message").add_argument("text")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(sys.stderr),
                                  logging.FileHandler(cfg["_state_dir"] / "ipo_bidder.log")])
    if args.cmd == "subs":
        return cmd_subs(cfg, args)
    if args.cmd == "ip":
        print(public_ip())
        return
    if args.cmd == "chat-id":
        return cmd_chat_id(cfg, args)
    upstox_keys = ("UPSTOX_API_KEY", "UPSTOX_TOTP_SECRET", "UPSTOX_PIN")
    required = {"test-auth": upstox_keys, "status": upstox_keys, "remind": upstox_keys, "sell": upstox_keys,
                "allotment": upstox_keys, "run": upstox_keys + ("UPSTOX_UPI",),
                "notify-test": ("TELEGRAM_BOT_TOKEN",), "ring-test": ("CALLMEBOT_USER",)}
    need = missing_secrets(cfg, required.get(args.cmd, ()))
    if need:
        msg = f"missing or placeholder in .env: {', '.join(need)}"
        if args.cmd == "run":  # the closing-day job must never fail silently
            Telegram(cfg["secrets"]["TELEGRAM_BOT_TOKEN"],
                     cfg["secrets"].get("TELEGRAM_CHAT_ID") or cfg.get("telegram", {}).get("chat_id", "")).send(
                f"⚠️ IPO bidder did NOT run: {msg}. Fix ~/ipo-bidder/.env on the box. "
                "Apply manually today if an IPO you want closes.")
        sys.exit(msg)
    if args.cmd == "test-auth":
        return cmd_test_auth(cfg, args)
    if args.cmd == "status":
        return cmd_status(cfg, args)
    if args.cmd == "ring-test":
        return cmd_ring_test(cfg, args)
    live = True if getattr(args, "live", False) else (False if getattr(args, "dry_run", False) else None)
    ctx = make_ctx(cfg, live)
    if args.cmd == "notify-test":
        ok = ctx.tg.send(f"IPO bidder test message · {now_ist().strftime('%d %b %H:%M')} · mode {'LIVE' if ctx.live else 'DRY-RUN'}")
        print("sent" if ok else "not sent (check TELEGRAM_BOT_TOKEN and [telegram] chat_id)")
        return
    if args.cmd == "notify":
        print("sent" if ctx.tg.send(args.text) else "not sent")
        return
    if args.cmd == "snapshot":  # a logger: its failures go to the log file, never to Telegram
        try:
            print(job_snapshot(ctx))
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("snapshot failed")
        return
    job = {"run": lambda c: job_run(c, recheck=args.recheck), "remind": job_remind, "sell": job_sell,
           "iplog": job_iplog, "allotment": job_allotment}[args.cmd]
    try:
        print(job(ctx))
    except Exception as e:  # noqa: BLE001 - report crashes to Telegram, then fail the unit
        import traceback
        tb = "".join(traceback.format_exception(e)).strip().splitlines()[-6:]
        advice = {
            "run": "No bids were placed by this run. If an IPO you want closes today, apply manually before 5 PM.",
            "remind": "If you applied to an IPO today, check your UPI app for its mandate request yourself.",
            "sell": "If shares of yours list today, check them in the Upstox app and sell manually.",
            "iplog": "Harmless: only the daily IP log was skipped.",
            "allotment": "Check allotment in the Upstox app (or the registrar's site) if one was due today.",
        }[args.cmd]
        retry = {"iplog": "", "run": " It will retry automatically in 4 minutes (up to twice).",
                 "remind": " The next reminder check runs in 10 minutes."}.get(
            args.cmd, " It will retry automatically in 10 minutes (up to twice).")
        ctx.tg.send(f"IPO bidder: the '{args.cmd}' job failed at {now_ist().strftime('%d %b %H:%M')}:\n"
                    f"{type(e).__name__}: {str(e)[:200]}\n\n{advice}{retry}")
        raise


if __name__ == "__main__":
    main()
