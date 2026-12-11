"""Build a BookingRequest from config.yaml + CLI flags + interactive prompts (in that priority:
flags override the file; anything still missing is asked for when running in a terminal)."""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Optional

import yaml

from models import BookingRequest, GuestInfo
from utils.timeparse import parse_date, parse_drop, parse_times

DEFAULT_CONFIG = Path(__file__).resolve().parent / "config.yaml"


class ConfigError(ValueError):
    pass


def load_yaml(path: Optional[str | Path]) -> dict[str, Any]:
    p = Path(path) if path else DEFAULT_CONFIG
    if not p.exists():
        if path:
            raise ConfigError(f"Config file not found: {p}")
        return {}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{p} must be a mapping")
    return data


def normalize_phone(raw: str, default_cc: str = "+91") -> tuple[str, str]:
    """'+91 98765-43210' → ('+91', '9876543210'); '09876543210' → ('+91', '9876543210')."""
    s = re.sub(r"[\s\-().]", "", str(raw))
    if s.startswith("00"):
        s = "+" + s[2:]
    cc = default_cc if default_cc.startswith("+") else f"+{default_cc}"
    if s.startswith("+"):
        if s.startswith(cc):
            s = s[len(cc):]
        elif s.startswith("+91") and len(s) == 13:
            cc, s = "+91", s[3:]
        else:
            raise ConfigError(f"Set guest_info.country_code to match {raw!r} (e.g. +44)")
    if cc == "+91":
        s = re.sub(r"^0", "", s)
        if s.startswith("91") and len(s) == 12:
            s = s[2:]
        if not re.fullmatch(r"[6-9]\d{9}", s):
            raise ConfigError(f"Indian mobile numbers are 10 digits starting 6-9; got {raw!r}")
    elif not re.fullmatch(r"\d{6,14}", s):
        raise ConfigError(f"Doesn't look like a phone number: {raw!r}")
    return cc, s


def _list(v: Any) -> list[str]:
    if v in (None, ""):
        return []
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    return [str(x).strip() for x in v if str(x).strip()]


OTP_SOURCES = ("terminal", "imessage", "webhook")


def _ask(label: str, default: Optional[str] = None, required: bool = True) -> str:
    if not sys.stdin.isatty():
        if required and default is None:
            raise ConfigError(f"Missing required value: {label}")
        return default or ""
    suffix = f" [{default}]" if default else ""
    while True:
        v = input(f"{label}{suffix}: ").strip()
        if v or default is not None or not required:
            return v or (default or "")


def build_request(args: Any, cfg: dict[str, Any], interactive: bool = True) -> BookingRequest:
    def pick(flag: str, key: str, fallback: Any = None) -> Any:
        v = getattr(args, flag, None) if args is not None else None
        return v if v not in (None, "", []) else cfg.get(key, fallback)

    guest_cfg = cfg.get("guest_info") or cfg.get("guest") or {}

    def ask(label: str, default: Optional[str] = None, required: bool = True) -> str:
        if interactive:
            return _ask(label, default, required)
        if required and default is None:
            raise ConfigError(f"Missing required value: {label}")
        return default or ""

    url = pick("url", "google_url") or cfg.get("url") or ask("Google Maps / share link or booking URL")
    date_raw = pick("date", "date") or ask("Date (e.g. 2026-12-19, 'saturday', '19 Dec')")
    times_raw = pick("times", "times") or ask("Preferred times, best first (e.g. 21:30, 20:30)")
    party_raw = pick("party", "party_size") or ask("Party size")
    name = pick("name", "", None) or guest_cfg.get("name") or ask("Full name (no initials)")
    phone_raw = pick("phone", "", None) or guest_cfg.get("phone") or guest_cfg.get("mobile") or ask("Mobile number")
    email = pick("email", "", None) or guest_cfg.get("email") or ask("Email (optional)", "", required=False)
    notes = pick("notes", "", None) or guest_cfg.get("special_requests") or guest_cfg.get("notes") or ""

    try:
        d = parse_date(str(date_raw))
        times = parse_times(times_raw if isinstance(times_raw, (list, str)) else str(times_raw))
        if not times:
            raise ConfigError("Give at least one preferred time")
        party = int(party_raw)
        if not 1 <= party <= 50:
            raise ConfigError("Party size must be 1-50")
        cc, phone = normalize_phone(str(phone_raw), str(guest_cfg.get("country_code") or "+91"))
    except ValueError as e:
        raise ConfigError(str(e)) from e

    drop_raw = pick("drop", "drop_time")
    drop, drop_auto = None, False
    if drop_raw:
        if str(drop_raw).strip().lower() == "auto":
            drop_auto = True
        else:
            try:
                drop = parse_drop(str(drop_raw))
            except ValueError as e:
                raise ConfigError(f"Bad drop_time {drop_raw!r}: {e}") from e

    seating = pick("seating", "seating", [])
    if isinstance(seating, str):
        seating = [s.strip() for s in seating.split(",") if s.strip()]

    split = str(pick("split", "split", "auto")).lower()
    if split not in ("auto", "allow", "never"):
        raise ConfigError("split must be auto, allow or never")
    try:
        max_bookings = int(pick("max_bookings", "max_bookings", 3))
        party_split = [int(x) for x in _list(pick("party_split", "party_split", []))]
    except ValueError as e:
        raise ConfigError(f"party_split / max_bookings must be numbers: {e}") from e
    if party_split and (sum(party_split) != party or min(party_split) < 1):
        raise ConfigError(f"party_split {'+'.join(map(str, party_split))} must add up to the party size ({party})")
    extra_names = _list(getattr(args, "extra_names", None) or guest_cfg.get("extra_names"))

    otp_cfg = cfg.get("otp") or {}
    sources = [x.lower() for x in _list(getattr(args, "otp", None) or otp_cfg.get("sources") or ["terminal"])]
    bad = [x for x in sources if x not in OTP_SOURCES]
    if bad:
        raise ConfigError(f"Unknown OTP source(s) {bad}; use {', '.join(OTP_SOURCES)}")
    if "terminal" not in sources:
        sources.append("terminal")          # typing the code yourself always works
    channel = str(getattr(args, "otp_channel", None) or otp_cfg.get("channel") or "auto").lower()
    if channel not in ("auto", "sms", "whatsapp"):
        raise ConfigError("otp channel must be auto, sms or whatsapp")

    flag = lambda name, key, default=False: bool(getattr(args, name, None) or cfg.get(key, default))
    return BookingRequest(
        url=str(url).strip(), date=d, times=times, party_size=party,
        guest=GuestInfo(name=str(name).strip(), phone=phone, country_code=cc, email=str(email or "").strip(),
                        notes=str(notes or "").strip(), extra_names=extra_names),
        seating=[s.lower() for s in seating],
        flexible_times=flag("flexible", "flexible_times"),
        drop_time=drop, drop_auto=drop_auto,
        rounds=int(pick("rounds", "rounds", 5)),
        watch_minutes=float(pick("watch", "watch_minutes", 0) or 0),
        dry_run=flag("dry_run", "dry_run"),
        proceed_to_payment=not flag("no_proceed", "no_proceed"),
        auto_confirm_free=flag("auto_confirm", "auto_confirm_free"),
        headless=flag("headless", "headless"),
        split=split, max_bookings=max(1, min(max_bookings, 6)), party_split=party_split,
        otp_sources=sources, otp_channel=channel,
        otp_webhook_port=int(getattr(args, "otp_port", None) or otp_cfg.get("webhook_port") or 8766),
        otp_webhook_token=str(otp_cfg.get("webhook_token") or ""),
    )
