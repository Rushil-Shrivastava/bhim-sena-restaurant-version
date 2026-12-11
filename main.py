#!/usr/bin/env python3
"""Restaurant reservation agent.

  python main.py book      --url <google/booking link> --date 2026-12-19 --times 21:30,20:30 --party 6 ...
  python main.py inspect   --url <link> --date 2026-12-19 --party 6     # plan + live seats, no browser
  python main.py resolve   <link>                                       # where does this link book?
  python main.py login     --phone 98xxxxxxxx [--via <airmenus url>]    # one-time OTP login before a drop
  python main.py otp-check [--otp imessage,webhook]                     # test automatic OTP reading
  python main.py ui        [--port 8765]                                # local web dashboard

Settings can also live in config.yaml (see config.example.yaml); flags override it.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from config import ConfigError, build_request, load_yaml, normalize_phone
from models import BookingRequest, GuestInfo, Status
from utils.events import EventBus

ROOT = Path(__file__).resolve().parent
logging.basicConfig(filename=ROOT / "reservation.log", level=logging.INFO, encoding="utf-8",
                    format="%(asctime)s %(levelname)s %(message)s")


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="YAML config (default: ./config.yaml if present)")
    p.add_argument("--url", help="Google share/Maps link or direct booking URL")
    p.add_argument("--date", help="2026-12-19 | saturday | '19 Dec'")
    p.add_argument("--times", help="Preferred times, best first: '21:30,9 PM,20:30'")
    p.add_argument("--party", type=int, help="Number of guests")
    p.add_argument("--seating", help="Seating keywords in preference order, e.g. 'table,bar' or 'community'")
    p.add_argument("--flexible", action="store_true", help="Also try other slots that day, nearest first")
    p.add_argument("--adapter", help="Force an adapter: airmenus | eazydiner | zomato | google_reserve | generic")
    p.add_argument("--split", choices=["auto", "allow", "never"],
                   help="Big parties: auto = split into several bookings only if no single booking fits (default); "
                        "allow = also split when single options are sold out; never")
    p.add_argument("--max-bookings", type=int, help="Most bookings one party may be split into (default 3)")
    p.add_argument("--party-split", help="Force the split yourself, e.g. '4,2' for 6 guests")


def _otp(p: argparse.ArgumentParser) -> None:
    p.add_argument("--otp", help="Where the OTP comes from: terminal (always on), imessage (Mac Messages with "
                                 "iPhone SMS forwarding), webhook (phone SMS-forwarder app). E.g. 'imessage,webhook'")
    p.add_argument("--otp-channel", choices=["auto", "sms", "whatsapp"],
                   help="AirMenus sends on WhatsApp by default; auto switches to SMS when imessage/webhook is on")
    p.add_argument("--otp-port", type=int, help="Webhook port (default 8766)")


def _browser(p: argparse.ArgumentParser) -> None:
    p.add_argument("--profile", type=Path, help="Chrome profile dir (default ~/.reservation-maker/chrome-profile)")
    p.add_argument("--engine", default="auto", choices=["auto", "patchright", "playwright"])
    p.add_argument("--headless", action="store_true", help="Testing only; booking sites + OTP need a visible browser")


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Restaurant reservation agent (book up to the OTP/payment handoff).")
    sub = ap.add_subparsers(dest="cmd")

    b = sub.add_parser("book", help="Book a table (default command)")
    _common(b); _browser(b); _otp(b)
    b.add_argument("--name"); b.add_argument("--phone"); b.add_argument("--email")
    b.add_argument("--extra-names", help="Full names for the 2nd, 3rd… booking of a split party: 'Asha Rao,Vikram Shah'")
    b.add_argument("--notes", help="Special requests, e.g. 'Counter seating, birthday'")
    b.add_argument("--drop", help="Wait until this IST time: '2026-12-14 20:00', 'monday 8pm', or 'auto'")
    b.add_argument("--rounds", type=int, help="Retry rounds over all options (default 5)")
    b.add_argument("--watch", type=float, help="After selling out, keep watching for cancellations N minutes")
    b.add_argument("--dry-run", action="store_true", help="Rehearse: fill everything, stop before OTP/submit")
    b.add_argument("--no-proceed", action="store_true", help="Stop at the filled checkout instead of opening payment")
    b.add_argument("--auto-confirm", action="store_true", help="Generic sites: submit if no payment/OTP is needed")

    i = sub.add_parser("inspect", help="Show the plan + live availability (no browser)")
    _common(i)

    r = sub.add_parser("resolve", help="Resolve a Google link to its booking page")
    r.add_argument("link")
    r.add_argument("--no-browser", action="store_true")

    lg = sub.add_parser("login", help="Log in once (OTP) so drops skip the OTP step")
    lg.add_argument("--config"); lg.add_argument("--url"); lg.add_argument("--phone")
    lg.add_argument("--via", help="Log in through another restaurant on the same platform (must have open dates)")
    _browser(lg); _otp(lg)

    oc = sub.add_parser("otp-check", help="Test that OTPs can be read automatically (Messages / webhook)")
    oc.add_argument("--config"); _otp(oc)
    oc.add_argument("--seconds", type=int, default=120, help="How long to wait for a test message")

    u = sub.add_parser("ui", help="Local web dashboard")
    u.add_argument("--host", default="127.0.0.1"); u.add_argument("--port", type=int, default=8765)
    u.add_argument("--config")

    if not argv or argv[0] not in {"book", "inspect", "resolve", "login", "otp-check", "ui", "-h", "--help"}:
        argv = ["book", *argv]
    return ap.parse_args(argv)


def cmd_book(args: argparse.Namespace) -> int:
    from engine import BookingEngine, summarize
    from utils.hitl import CliHandoff
    cfg = load_yaml(args.config)
    req = build_request(args, cfg)
    events = EventBus()
    eng = BookingEngine(req, events, CliHandoff(events), profile_dir=args.profile or cfg.get("profile_dir"),
                        browser_engine=args.engine, adapter_name=args.adapter)
    res = eng.run()
    print("\n" + summarize(res))
    return 0 if res.status in (Status.CONFIRMED, Status.HANDED_OFF, Status.DRY_RUN_OK) else 1


def _light_request(args: argparse.Namespace, cfg: dict) -> BookingRequest:
    """Enough of a request for planning: no guest details needed."""
    from config import parse_date, parse_times
    url = args.url or cfg.get("google_url") or cfg.get("url")
    if not url:
        raise ConfigError("--url is required")
    return BookingRequest(
        url=url, date=parse_date(str(args.date or cfg.get("date") or "today")),
        times=parse_times(args.times or cfg.get("times") or "20:00"),
        party_size=int(args.party or cfg.get("party_size") or 2),
        guest=GuestInfo(name="-", phone="9999999999"),
        seating=[s.strip().lower() for s in (args.seating or ",".join(cfg.get("seating") or [])).split(",") if s.strip()],
        flexible_times=bool(args.flexible or cfg.get("flexible_times")),
        split=str(args.split or cfg.get("split") or "auto"),
        max_bookings=int(args.max_bookings or cfg.get("max_bookings") or 3),
        party_split=[int(x) for x in str(args.party_split or ",".join(map(str, cfg.get("party_split") or []))).split(",")
                     if x.strip()])


def cmd_inspect(args: argparse.Namespace) -> int:
    from engine import BookingEngine
    from utils.hitl import CliHandoff
    cfg = load_yaml(args.config)
    req = _light_request(args, cfg)
    ev = EventBus()
    eng = BookingEngine(req, ev, CliHandoff(ev), adapter_name=args.adapter)
    pf = eng.plan()
    d = pf.details
    if d.get("notices"):
        print("\nRestaurant notices:\n  - " + "\n  - ".join(d["notices"]))
    if d.get("groups"):
        print(f"\nSeating on {req.date:%A}s:\n  - " + "\n  - ".join(d["groups"]))
    if d.get("remaining"):
        print("\nLive seats left:")
        for g, slots in d["remaining"].items():
            print(f"  {g}: " + ", ".join(f"{t}={n}" for t, n in slots.items()))
    print(f"\nOpen now: {pf.is_open}   Ready: {pf.ok}")
    if pf.suggested_drop:
        print(f"Next drop: {pf.suggested_drop:%a %d %b %Y %I:%M %p} IST  (book with --drop auto)")
    return 0 if pf.ok else 1


def cmd_resolve(args: argparse.Namespace) -> int:
    from resolver import resolve
    info = resolve(args.link, EventBus(), use_browser=not args.no_browser)
    for k, v in info.to_dict().items():
        if v:
            print(f"{k:>15}: {v}")
    return 0 if info.booking_url else 1


def cmd_login(args: argparse.Namespace) -> int:
    from datetime import time as dtime
    from engine import BookingEngine
    from utils.hitl import CliHandoff
    from utils.timeparse import now_ist
    cfg = load_yaml(args.config)
    guest = cfg.get("guest_info") or {}
    phone_raw = args.phone or guest.get("phone") or input("Mobile number: ")
    cc, phone = normalize_phone(phone_raw, str(guest.get("country_code") or "+91"))
    url = args.via or args.url or cfg.get("google_url") or cfg.get("url") or input("Restaurant link: ")
    otp = _otp_settings(args, cfg)
    req = BookingRequest(url=url, date=now_ist().date(), times=[dtime(20, 0)], party_size=1,
                         guest=GuestInfo(name=guest.get("name", "-"), phone=phone, country_code=cc),
                         headless=args.headless, **otp)
    ev = EventBus()
    eng = BookingEngine(req, ev, CliHandoff(ev), profile_dir=args.profile or cfg.get("profile_dir"),
                        browser_engine=args.engine)
    return 0 if eng.login() else 1


def _otp_settings(args: argparse.Namespace, cfg: dict) -> dict:
    from config import OTP_SOURCES
    o = cfg.get("otp") or {}
    raw = args.otp or o.get("sources") or ["terminal"]
    sources = [x.strip().lower() for x in (raw.split(",") if isinstance(raw, str) else raw) if str(x).strip()]
    if any(x not in OTP_SOURCES for x in sources):
        raise ConfigError(f"OTP sources must be among {', '.join(OTP_SOURCES)}")
    return {"otp_sources": sources, "otp_channel": args.otp_channel or o.get("channel") or "auto",
            "otp_webhook_port": int(args.otp_port or o.get("webhook_port") or 8766),
            "otp_webhook_token": str(o.get("webhook_token") or "")}


def cmd_otp_check(args: argparse.Namespace) -> int:
    """Start the configured OTP sources and wait for one test message."""
    import time
    from utils.otp import INBOX, OtpSources, check_messages_access
    from utils.hitl import CliHandoff
    cfg = load_yaml(args.config)
    otp = _otp_settings(args, cfg)
    if otp["otp_sources"] == ["terminal"]:
        otp["otp_sources"] = ["imessage", "webhook"]
    ev = EventBus()
    if "imessage" in otp["otp_sources"]:
        ok, msg = check_messages_access()
        print(("✓ " if ok else "✗ ") + msg)
    req = BookingRequest(url="-", date=__import__("datetime").date.today(), times=[], party_size=1,
                         guest=GuestInfo("-", "9999999999"), **otp)
    src = OtpSources(req, ev)
    CliHandoff(ev)                      # starts the stdin reader so typed codes also land in the inbox
    INBOX.arm()
    src.start()
    print(f"\nSend yourself a test SMS like 'Your OTP is 482913' (or call the webhook, or type 6 digits here). "
          f"Waiting {args.seconds}s…")
    end = time.monotonic() + args.seconds
    try:
        while time.monotonic() < end:
            got = INBOX.poll()
            if got:
                print(f"✓ Received code {got[0]} via {got[1]}. Automatic OTP entry will work.")
                return 0
            time.sleep(0.3)
    finally:
        src.stop()
    print("✗ Nothing received.")
    return 1


def cmd_ui(args: argparse.Namespace) -> int:
    import uvicorn
    from webui.server import create_app
    app = create_app(config_path=args.config)
    print(f"Dashboard → http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    from utils.osdeps import setup_console
    setup_console()
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return {"book": cmd_book, "inspect": cmd_inspect, "resolve": cmd_resolve,
                "login": cmd_login, "otp-check": cmd_otp_check, "ui": cmd_ui}[args.cmd](args)
    except ConfigError as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
