"""AirMenus adapter (bookings.airmenus.in), used by Naru Noodle Bar, Katana and others.

Flow, verified live against /katana/order (Dec 2026):

  /<brand>/<outlet>        react-calendar; each tile's accessible name is the full date
                           ("19 December 2026" en-GB / "December 19, 2026" en-US).
                           Below it, one card per *slot group* ("RAMEN BAR SEATING",
                           "TABLE - 1 (Seats 6)", "Community Seating") with a BOOK button.
                           BOOK is gated by reCAPTCHA Enterprise, so use a real, warmed-up
                           Chrome profile.
  /<brand>/<outlet>/slots  time boxes "09:30 PM / 8 LEFT" (or SOLD OUT), a guest counter
                           (buttons holding img "minus"/"plus"), CONTINUE.
  modal                    "Verify Your Number": #otpMobile + SEND OTP. It's skipped if
                           localStorage["auth"] holds a token. That login is shared by every
                           AirMenus restaurant, so `main.py login` can do it ahead of a drop.
  OTP sheet                after SEND OTP: six inputs aria-label "OTP digit N of 6". Sent on WhatsApp
                           first; "Send OTP on SMS instead" re-sends by SMS (India only). Filling all
                           six boxes auto-verifies. The bot types codes from utils/otp.INBOX.
  checkout                 name / email / house-rules checkbox / PROCEED → Razorpay.

Big parties: the planner (combos_at) splits a party over several bookings at the same time when
no single seating takes everyone, respecting per-booking min/max, whole-table bookings and
the seats/tables left per slot.

Improvements over the recorded script: the seating card is chosen by *title* using the
public config API (party size vs min/max pax, so a party of 6 at Naru goes to a TABLE card,
since the ramen bar caps at 3). The counter is read and adjusted to the exact value instead
of blind-clicked. Read-only APIs are used to detect the drop instantly and to skip
sold-out slots without touching the UI.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from itertools import combinations_with_replacement
from typing import Any, Callable, Optional

import httpx

from adapters.base import BookingAdapter
from models import AttemptOutcome, Candidate, Option, Preflight
from utils.debug import capture
from utils.otp import INBOX
from utils.stealth import PW_ERRORS, PW_TIMEOUTS
from utils.timeparse import (WEEKDAYS, date_label_regex, find_times, fmt12, infer_weekly_drop,
                             minutes_apart, now_ist, order_by_preference)

API = "https://apis.airmenus.in/api/"
URL_RE = re.compile(r"^https?://bookings\.airmenus\.in/(?P<brand>[^/?#]+)/(?P<outlet>[^/?#]+)", re.I)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

BOOKED_OUT_RE = re.compile(
    r"seats aren.t available for the selected slot|modify your booking to decrease|"
    r"slot is (?:no longer|not) available|booked out", re.I)
SUCCESS_RE = re.compile(
    r"booking (?:is )?(?:confirmed|successful|received|placed)|reservation (?:confirmed|received|successful)|"
    r"payment (?:successful|received)|thank you for (?:your )?(?:booking|reservation)", re.I)
OTP_BOX = 'input[aria-label^="OTP digit"], input[autocomplete="one-time-code"]'
OTP_ERR_RE = re.compile(r"expired|maximum verification attempts|already been completed|invalid|incorrect|wrong", re.I)
GROUP_NOTICE_RE = re.compile(r"larger than|large (?:group|part)|multiple tables|groups? of|more than \d+ (?:guest|people)", re.I)


# --------------------------------------------------------------------------- API layer
@dataclass
class SlotGroup:
    title: str
    description: str
    times: list[time]
    min_pax: int
    max_pax: int
    table_mode: bool       # counter counts tables, not guests (Naru "TABLE - 1 (Seats 6)")
    capacity: int          # max guests this booking covers
    price: str
    order: int
    slot_pax: dict[time, int] = field(default_factory=dict)   # units per slot (seats, or tables)

    @property
    def lo(self) -> int:
        """Fewest guests one booking of this group can cover."""
        return 1 if self.table_mode else self.min_pax

    @property
    def hi(self) -> int:
        return self.capacity

    def fits(self, party: int) -> bool:
        return self.lo <= party <= self.hi

    def counter_target(self, party: int) -> int:
        if self.table_mode:             # one table covers the whole party
            return max(self.min_pax, 1)
        return party

    units = counter_target              # seats/tables one booking consumes from the slot's pool

    def summary(self) -> str:
        unit = f"whole table, seats {self.capacity}" if self.table_mode else f"{self.min_pax}-{self.max_pax} guests"
        times = ", ".join(t.strftime("%H:%M") for t in self.times)
        return f"{self.title} ({unit}, INR {self.price}) → {times}"


class AirMenusAPI:
    """Read-only public endpoints the booking page itself calls."""

    def __init__(self, brand: str, outlet_short: str, timeout: float = 6.0):
        self.brand, self.outlet_short = brand, outlet_short
        self._http = httpx.Client(timeout=timeout, headers={
            "User-Agent": UA, "Origin": "https://bookings.airmenus.in",
            "Referer": f"https://bookings.airmenus.in/{brand}/{outlet_short}"})
        self._outlet: Optional[dict] = None
        self._cfg: Optional[dict] = None

    def outlet(self) -> dict:
        if self._outlet is None:
            r = self._http.get(API + "restaurant/details/bookings/", params={"rest_short_name": self.brand})
            r.raise_for_status()
            data = r.json()
            outlets = data.get("outlets") or []
            match = next((o for o in outlets if o.get("short_name") == self.outlet_short), outlets[0] if outlets else None)
            if not match:
                raise RuntimeError(f"No AirMenus outlet '{self.outlet_short}' for brand '{self.brand}'")
            self._outlet = {**match, "brand_name": data.get("name")}
        return self._outlet

    def config(self, fresh: bool = False) -> dict:
        if self._cfg is None or fresh:
            r = self._http.get(API + f"reservations/config/{self.outlet()['id']}/")
            r.raise_for_status()
            self._cfg = r.json()
        return self._cfg

    def groups(self, d: date, cfg: Optional[dict] = None) -> list[SlotGroup]:
        cfg = cfg or self.config()
        day = (cfg.get("setting") or {}).get(WEEKDAYS[d.weekday()]) or {}
        out = []
        for i, g in enumerate(day.get("slot_groups") or []):
            title = (g.get("title") or "").strip()
            slots = g.get("available_times") or []
            if not title or not slots:
                continue
            s0 = slots[0]
            times, pax = [], {}
            for s in slots:
                try:
                    hh, mm = str(s.get("time", "")).split(":")[:2]
                    t = time(int(hh), int(mm))
                except ValueError:
                    continue
                times.append(t)
                if isinstance(s.get("pax"), (int, float)):
                    pax[t] = int(s["pax"])
            table = bool(s0.get("enable_table_booking"))
            max_pax = int(s0.get("max_pax") or 1)
            out.append(SlotGroup(
                title=title, description=re.sub(r"\s+", " ", g.get("description") or "").strip(),
                times=times, min_pax=int(s0.get("min_pax") or 1), max_pax=max_pax, table_mode=table,
                capacity=int(s0.get("max_table_pax") or max_pax) if table else max_pax,
                price=str(s0.get("price") or "?"), order=i, slot_pax=pax))
        return out

    def date_bookable(self, d: date, cfg: Optional[dict] = None) -> tuple[bool, str]:
        cfg = cfg or self.config()
        s = cfg.get("setting") or {}
        wd = WEEKDAYS[d.weekday()]
        today = now_ist().date()
        if d < today:
            return False, "date is in the past"
        if not (s.get(wd) or {}).get("is_open"):
            return False, f"{wd.capitalize()}s are closed for booking right now"
        ahead = s.get("days_ahead")
        if isinstance(ahead, int) and d > today + timedelta(days=max(ahead - 1, 0)):
            return False, f"only {ahead} days ahead are bookable (opens around {d - timedelta(days=ahead - 1):%d %b})"
        cut = str(s.get("cut_off_date") or "")[:10]
        if cut and re.fullmatch(r"\d{4}-\d{2}-\d{2}", cut) and d.isoformat() > cut:
            return False, f"bookings currently only open up to {cut}"
        if any(str(x)[:10] == d.isoformat() for x in (s.get("skip_dates") or [])):
            return False, "date is blocked by the restaurant"
        return True, "open"

    def remaining(self, group_title: str, d: date) -> Optional[dict[time, int]]:
        """Seats/tables left per time slot, e.g. {21:30: 8}. None if unknown."""
        try:
            r = self._http.get(API + "reservations/slot_group/remaining/paxs/", params={
                "group_title": group_title, "booking_dt": d.isoformat(), "outlet_id": self.outlet()["id"]})
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError, KeyError):
            return None
        if not isinstance(data, dict) or not data:
            return None
        out = {}
        for k, v in data.items():
            if re.fullmatch(r"\d{1,2}:\d{2}", str(k)) and isinstance(v, (int, float)):
                hh, mm = k.split(":")
                out[time(int(hh), int(mm))] = int(v)
        return out

    def notices(self, cfg: Optional[dict] = None) -> list[str]:
        cfg = cfg or self.config()
        hp = ((cfg.get("setting") or {}).get("header_points") or {}).get("points") or []
        flat: list[str] = []
        for group in hp:
            flat += [str(x).strip() for x in (group if isinstance(group, list) else [group]) if str(x).strip()]
        return flat


# --------------------------------------------------------------------------- split planner
Booking = tuple[SlotGroup, int]                 # (seating group, guests in this booking)
LeftFn = Callable[[SlotGroup, time], Optional[int]]


def distribute(groups: tuple[SlotGroup, ...], party: int) -> list[int]:
    """Spread guests as evenly as the groups allow (3+3 rather than 5+1)."""
    sizes = [g.lo for g in groups]
    rest = party - sum(sizes)
    while rest > 0:
        room = [i for i, g in enumerate(groups) if sizes[i] < g.hi]
        i = min(room, key=lambda k: (sizes[k], k))
        sizes[i] += 1
        rest -= 1
    return sizes


def units_ok(bookings: list[Booking], t: time, left: LeftFn) -> bool:
    """Do all bookings fit into what the slot has left (live count, else the configured pool)?"""
    need: Counter[str] = Counter()
    by_title = {}
    for g, n in bookings:
        need[g.title] += g.units(n)
        by_title[g.title] = g
    for title, n in need.items():
        g = by_title[title]
        avail = left(g, t)
        if avail is None:
            avail = g.slot_pax.get(t)
        if avail is not None and n > avail:
            return False
    return True


def combos_at(groups: list[SlotGroup], t: time, party: int, max_n: int, left: LeftFn,
              pref: Callable[[SlotGroup], int]) -> list[list[Booking]]:
    """Every way to seat `party` at time t with at most max_n bookings, best first.

    Best = fewest bookings, then seating preference, then fewest empty seats, then fewest
    different seating types. Splits where one booking could be dropped are skipped (no table
    of 6 plus a bar seat for a party of 6).
    """
    avail = [g for g in groups if t in g.times]
    scored = []
    for n in range(1, max(1, max_n) + 1):
        for combo in combinations_with_replacement(avail, n):
            hi = sum(g.hi for g in combo)
            if not sum(g.lo for g in combo) <= party <= hi:
                continue
            if n > 1 and any(hi - g.hi >= party for g in combo):
                continue
            sizes = distribute(combo, party)
            bookings = sorted(zip(combo, sizes), key=lambda b: (not b[0].table_mode, -b[1], b[0].order))
            if not units_ok(bookings, t, left):
                continue
            score = (n, sum(pref(g) for g in combo), hi - party, len({g.title for g in combo}),
                     sum(g.order for g in combo))
            scored.append((score, bookings))
    scored.sort(key=lambda s: s[0])
    return [b for _, b in scored]


def forced_split(groups: list[SlotGroup], t: time, sizes: list[int], left: LeftFn,
                 pref: Callable[[SlotGroup], int]) -> Optional[list[Booking]]:
    """Seat a user-given split (e.g. 4+2) at time t, biggest booking first."""
    chosen: list[Booking] = []
    for n in sorted(sizes, reverse=True):
        fits = sorted((g for g in groups if t in g.times and g.fits(n)),
                      key=lambda g: (pref(g), g.hi - n, g.order))
        pick = next((g for g in fits if units_ok(chosen + [(g, n)], t, left)), None)
        if not pick:
            return None
        chosen.append((pick, n))
    return chosen


def to_option(bookings: list[Booking], t: time, offset: int = 0, note: str = "") -> Option:
    return Option([Candidate(t, g.title, g.counter_target(n), guests=n, index=offset + i,
                             note="table" if g.table_mode else f"{n} guests")
                   for i, (g, n) in enumerate(bookings)], note)


# --------------------------------------------------------------------------- adapter
class AirMenusAdapter(BookingAdapter):
    platform = "airmenus"
    url_patterns = (URL_RE,)

    def __init__(self, *a: Any, **kw: Any):
        super().__init__(*a, **kw)
        m = URL_RE.match(self.url)
        if not m:
            raise ValueError(f"Not an AirMenus URL: {self.url}")
        self.order_url = f"https://bookings.airmenus.in/{m['brand']}/{m['outlet']}"
        self.api = AirMenusAPI(m["brand"], m["outlet"])
        self._api_ok = True
        self._success_hint = ""
        self._groups: list[SlotGroup] = []

    # ---------------------------------------------------------------- planning
    def _pref(self, g: SlotGroup) -> int:
        prefs = [p.lower() for p in self.request.seating]
        hay = f"{g.title} {g.description}".lower()
        return next((i for i, p in enumerate(prefs) if p in hay), len(prefs))

    def _rank(self, groups: list[SlotGroup]) -> list[SlotGroup]:
        party = self.request.party_size
        return sorted(groups, key=lambda g: (self._pref(g), g.capacity - party, g.order))

    @staticmethod
    def _no_live(g: SlotGroup, t: time) -> Optional[int]:
        return None

    def _live_left(self) -> LeftFn:
        cache: dict[str, Optional[dict[time, int]]] = {}

        def left(g: SlotGroup, t: time) -> Optional[int]:
            if g.title not in cache:
                cache[g.title] = self.api.remaining(g.title, self.request.date)
            return (cache[g.title] or {}).get(t)
        return left

    def _options(self, groups: list[SlotGroup], party: int, left: LeftFn, offset: int = 0,
                 only_time: Optional[time] = None) -> list[Option]:
        req = self.request
        all_times = [t for g in groups for t in g.times]
        times = [only_time] if only_time else order_by_preference(all_times, req.times, req.flexible_times)
        mode = (req.split or "auto").lower()
        fits_somewhere = any(g.fits(party) for g in groups)
        wanted = set(req.times) | ({only_time} if only_time else set())
        out: list[Option] = []
        for t in times:
            # auto: split at a time you asked for when no single booking seats everyone *then*;
            # at --flexible fallback times only if no single booking fits anywhere.
            fits_now = any(g.fits(party) for g in groups if t in g.times)
            may_split = mode == "allow" or (mode == "auto" and not fits_now and (t in wanted or not fits_somewhere))
            max_n = req.max_bookings if may_split else 1
            if req.party_split and not only_time:
                b = forced_split(groups, t, req.party_split, left, self._pref)
                if b:
                    out.append(to_option(b, t, offset, "your split"))
                continue
            combos = combos_at(groups, t, party, max_n, left, self._pref)
            out += [to_option(b, t, offset) for b in combos if len(b) == 1]
            out += [to_option(b, t, offset, "split") for b in combos if len(b) > 1][:3]
        return out

    def preflight(self) -> Preflight:
        pf = Preflight()
        req = self.request
        try:
            cfg = self.api.config(fresh=True)
            outlet = self.api.outlet()
        except Exception as e:  # API down / changed → still usable via pure UI matching
            self._api_ok = False
            pf.warnings.append(f"AirMenus API unavailable ({e}); will match seating on-page.")
            sizes = req.party_split or [req.party_size]
            pf.options = [Option([Candidate(t, None, n, guests=n, index=i) for i, n in enumerate(sizes)])
                          for t in req.times]
            return pf

        self.info.name = self.info.name or outlet.get("brand_name") or outlet.get("name")
        self._success_hint = ((cfg.get("extra_config") or {}).get("success_page_custom_message") or "")[:40]
        notices = self.api.notices(cfg)
        pf.details["notices"] = notices[:6]
        drop = infer_weekly_drop(" ".join(notices), now_ist())
        if drop:
            pf.suggested_drop = drop
            pf.messages.append(f"Restaurant says reservations open weekly → next drop {drop:%a %d %b, %I:%M %p} IST")

        open_, reason = self.api.date_bookable(req.date, cfg)
        pf.is_open = open_
        pf.messages.append(f"{req.date:%a %d %b}: {'OPEN for booking' if open_ else 'not bookable yet - ' + reason}")

        groups = self.api.groups(req.date, cfg)
        pf.details["groups"] = [g.summary() for g in groups]
        if not groups:
            pf.ok = False
            pf.warnings.append(f"No seating is configured for {WEEKDAYS[req.date.weekday()].capitalize()}s.")
            return pf

        self._groups = groups
        party = req.party_size
        caps = "; ".join(f"{g.title}: {'≤' + str(g.capacity) if g.table_mode else f'{g.min_pax}-{g.max_pax}'}"
                         for g in groups)
        fitting = [g for g in groups if g.fits(party)]
        if req.party_split and sum(req.party_split) != party:
            pf.ok = False
            pf.warnings.append(f"Your split {'+'.join(map(str, req.party_split))} doesn't add up to {party} guests.")
            return pf
        if not fitting and (req.split or "auto").lower() == "never" and not req.party_split:
            pf.ok = False
            pf.warnings.append(f"No seating option takes a party of {party} in one booking ({caps}). "
                               f"Allow splitting it into several bookings (--split auto).")
            return pf
        if fitting:
            pf.messages.append("Seating that fits in one booking, best first: "
                               + " | ".join(g.title for g in self._rank(fitting)))
        elif not req.party_split:
            pf.messages.append(f"A party of {party} doesn't fit one booking here ({caps}), "
                               f"so it'll be split into up to {req.max_bookings} bookings at the same time.")

        usable = fitting if fitting and not req.party_split else groups
        offered = sorted({t for g in usable for t in g.times})
        for t in req.times:
            if offered and t not in offered:
                near = min(offered, key=lambda o: minutes_apart(o, t))
                pf.warnings.append(f"{fmt12(t)} isn't a slot here (slots: {', '.join(fmt12(o) for o in offered)}); "
                                   f"nearest is {fmt12(near)}. Add it or use --flexible.")
        pf.options = self._options(groups, party, self._no_live)
        if not pf.options:
            pf.ok = False
            if not fitting and not req.party_split:
                pf.warnings.append(f"Can't seat {party} even across {req.max_bookings} bookings at one of your "
                                   f"times ({caps}). Try --max-bookings, --flexible or other times.")
            else:
                pf.warnings.append("None of your preferred times exist for the seating that fits you.")
            return pf

        splits = [o for o in pf.options if o.is_split]
        if splits:
            pf.warnings.append(
                f"Split plan (e.g. {splits[0].label}): these are separate reservations, each paid separately, "
                "and the restaurant may not seat them together. Each one is held at the payment screen in its own "
                "Chrome tab, so you only pay once all of them are secured.")
            if not req.guest.extra_names:
                pf.warnings.append("All split bookings will be under one name/number. Some places allow one booking "
                                   "per person: give other guests' full names with guest_info.extra_names.")
            for n in notices:
                if GROUP_NOTICE_RE.search(n):
                    pf.warnings.append(f"Restaurant note: {n}")

        if open_:
            for g in groups:
                left = self.api.remaining(g.title, req.date)
                if left:
                    pf.details.setdefault("remaining", {})[g.title] = {t.strftime("%H:%M"): n for t, n in sorted(left.items())}
        return pf

    def is_open(self) -> Optional[bool]:
        if not self._api_ok:
            return None
        try:
            return self.api.date_bookable(self.request.date, self.api.config(fresh=True))[0]
        except Exception:
            return None

    def refresh_options(self, options: list[Option]) -> list[Option]:
        """Skip options the live seat counts say can't work (cheap; avoids slow UI round-trips)."""
        if not self._api_ok or not options or not self._groups:
            return options
        by_title = {g.title: g for g in self._groups}
        left = self._live_left()
        keep = []
        for o in options:
            bookings = [(by_title[c.seating], c.guests or self.request.party_size)
                        for c in o.bookings if c.seating in by_title]
            if o.time and len(bookings) == len(o.bookings) and not units_ok(bookings, o.time, left):
                self.events.debug(f"skip {o.label}: not enough left per the live counts")
                continue
            keep.append(o)
        return keep

    def replan(self, t: Optional[time], guests: int, held: list[Candidate], failed: Candidate) -> list[Option]:
        """Another way to seat the guests still unseated, at the same time, after `failed` fell through."""
        if not self._api_ok or not self._groups or t is None:
            return []
        groups = [g for g in self._groups if g.title != failed.seating]
        return self._options(groups, guests, self._live_left(), offset=len(held), only_time=t)

    # ---------------------------------------------------------------- browser
    def _auth_state(self, page) -> dict:
        try:
            return page.evaluate("""() => { try { const a = JSON.parse(localStorage.getItem('auth') || '{}');
                return {access: !!a.access, phone: a.phone || null}; } catch (e) { return {access: false}; } }""")
        except PW_ERRORS:
            return {"access": False}

    def _wait_order_ready(self, page, timeout: int = 15000) -> None:
        page.wait_for_function(
            """() => document.querySelector('.react-calendar__tile, button abbr[aria-label]')
                     || /no available dates|no available timings|sold out/i.test(document.body.innerText)""",
            timeout=timeout)

    def warm_up(self, page) -> None:
        page.goto(self.order_url, wait_until="domcontentloaded")
        try:
            self._wait_order_ready(page)
        except PW_TIMEOUTS:
            self.events.warn("Order page is slow to render; continuing.")
        st = self._auth_state(page)
        if st.get("access"):
            ph = str(st.get("phone") or "")
            self.events.ok(f"Logged in to AirMenus{(' as ******' + ph[-4:]) if ph else ''}: OTP step should be skipped.")
        else:
            self.events.warn("Not logged in to AirMenus: you'll get an OTP at checkout. Tip: run "
                             "`python main.py login` before a drop to skip it.")

    def _select_date(self, page, d: date) -> str:
        rx = date_label_regex(d)
        tile = page.get_by_role("button", name=rx)
        for _ in range(4):
            if tile.count():
                break
            nxt = page.locator(".react-calendar__navigation__next-button")
            if not nxt.count() or nxt.first.is_disabled():
                break
            nxt.first.click()
            page.wait_for_timeout(120)
        if not tile.count():
            return "missing"
        tile = tile.first
        if tile.is_disabled():
            return "disabled"
        tile.click()
        try:
            page.get_by_role("button", name="BOOK", exact=True).first.wait_for(timeout=6000)
        except PW_TIMEOUTS:
            body = page.locator("body").inner_text(timeout=2000)
            if re.search(r"no available timings|check other dates", body, re.I):
                return "disabled"
            return "missing"
        return "ok"

    def _page_group_titles(self, page) -> list[str]:
        return page.evaluate("""() => [...document.querySelectorAll('button')]
            .filter(b => b.innerText.trim() === 'BOOK')
            .map(b => (b.parentElement && b.parentElement.innerText || '').replace('BOOK', '').trim())
            .filter(Boolean)""")

    def _open_group(self, page, title: str) -> bool:
        book = page.get_by_role("button", name="BOOK", exact=True)
        card = page.locator("div").filter(has=page.get_by_text(title, exact=True)).filter(has=book).last
        if not card.count():
            loose = re.compile(rf"^\s*{re.escape(title)}\s*$", re.I)
            card = page.locator("div").filter(has=page.get_by_text(loose)).filter(has=book).last
        if not card.count():
            self.events.warn(f"Seating card '{title}' not on page. Cards: {self._page_group_titles(page)}")
            return False
        btn = card.get_by_role("button", name="BOOK", exact=True).first
        btn.scroll_into_view_if_needed(timeout=3000)
        btn.click()
        try:  # BOOK → reCAPTCHA check → /slots
            page.wait_for_url(re.compile(r"/slots/?(?:[?#].*)?$"), timeout=15000)
            return True
        except PW_TIMEOUTS:
            capture(page, "book-did-not-open-slots")
            self.events.warn("BOOK didn't open the slot page (reCAPTCHA or slow network).")
            return False

    def _read_slots(self, page) -> list[dict]:
        boxes = page.locator('[class*="time_box"]')
        try:
            boxes.first.wait_for(timeout=8000)
        except PW_TIMEOUTS:
            boxes = page.locator("p, button, [role=button]").filter(
                has_text=re.compile(r"^\s*\d{1,2}:\d{2}\s*[AP]M", re.I))
        out = []
        for i in range(min(boxes.count(), 40)):
            loc = boxes.nth(i)
            try:
                text = loc.inner_text(timeout=1000)
            except PW_ERRORS:
                continue
            ts = find_times(text)
            if not ts:
                continue
            left = re.search(r"(\d+)\s*left", text, re.I)
            out.append({"time": ts[0], "left": int(left.group(1)) if left else None,
                        "sold": bool(re.search(r"sold\s*out|unavailable|full", text, re.I)), "loc": loc})
        return out

    def _pick_time(self, page, cand: Candidate) -> tuple[str, str]:
        slots = self._read_slots(page)
        match = next((s for s in slots if s["time"] == cand.time), None)
        if not match:
            offered = ", ".join(fmt12(s["time"]) for s in slots) or "none"
            return "missing", f"{fmt12(cand.time)} not offered (offered: {offered})"
        need = cand.counter_target or self.request.party_size
        if match["sold"]:
            return "sold_out", f"{cand.label} is SOLD OUT"
        if match["left"] is not None and match["left"] < need:
            return "sold_out", f"{cand.label}: only {match['left']} left"
        match["loc"].click()
        return "ok", ""

    def _set_counter(self, page, target: int) -> Optional[int]:
        plus = page.locator('button:has([aria-label="plus"]), button:has([data-icon="plus"])').first
        minus = page.locator('button:has([aria-label="minus"]), button:has([data-icon="minus"])').first
        try:
            plus.wait_for(state="visible", timeout=5000)      # renders after the slot data loads
        except PW_TIMEOUTS:
            self.events.warn("Guest counter not found; continuing without it.")
            return None
        wrap = plus.locator("xpath=..")

        def read() -> Optional[int]:
            m = re.search(r"\d+", wrap.inner_text(timeout=1500))
            return int(m.group()) if m else None

        for _ in range(30):
            v = read()
            if v is None or v == target:
                return v
            btn = plus if v < target else minus
            if btn.is_disabled():
                return v
            btn.click()
            for _ in range(30):                       # wait ≤1.5s for the value to change
                page.wait_for_timeout(50)
                if read() != v:
                    break
            else:
                return v                               # capped (max seats reached)
        return read()

    def _click_continue(self, page) -> bool:
        btn = page.get_by_role("button", name=re.compile(r"^\s*continue\s*$", re.I)).first
        for _ in range(30):
            if btn.count() and btn.is_enabled():
                btn.click()
                return True
            page.wait_for_timeout(100)
        hint = page.locator("body").inner_text(timeout=2000)
        m = re.search(r"please select at ?least[^\n]*", hint, re.I)
        self.events.warn(f"CONTINUE stayed disabled{': ' + m.group(0) if m else ''}")
        return False

    # ---- after CONTINUE ----------------------------------------------------
    def _payment_open(self, page) -> bool:
        # The Razorpay script is preloaded on the page, so only a *visible* checkout iframe counts.
        frames = page.locator('iframe[src*="razorpay"], iframe.razorpay-checkout-frame')
        try:
            return any(frames.nth(i).is_visible() for i in range(min(frames.count(), 4)))
        except PW_ERRORS:
            return False

    def _state(self, page) -> Optional[str]:
        if self._payment_open(page):
            return "payment"
        try:
            body = page.locator("body").inner_text(timeout=1500)
        except PW_ERRORS:
            return None
        if BOOKED_OUT_RE.search(body):
            return "booked_out"
        if page.locator("#otpMobile").is_visible() or page.locator(OTP_BOX).first.is_visible() \
                or re.search(r"verify your number|enter (?:the )?otp|digit OTP to your", body, re.I):
            return "otp"
        if page.locator('input[name="name"]').is_visible() or page.get_by_role(
                "button", name=re.compile(r"^\s*proceed", re.I)).count():
            return "checkout"
        if SUCCESS_RE.search(body) or (self._success_hint and self._success_hint in body):
            return "success"
        return None

    def _wait_state(self, page, timeout_s: float = 15, want: tuple[str, ...] = ()) -> Optional[str]:
        deadline = now_ist().timestamp() + timeout_s
        st = None
        while now_ist().timestamp() < deadline:
            st = self._state(page)
            if st and (not want or st in want):
                return st
            page.wait_for_timeout(200)
        return st

    def _modify_booking(self, page) -> None:
        try:
            page.get_by_role("button", name=re.compile(r"modify booking", re.I)).first.click(timeout=2000)
        except PW_ERRORS:
            pass

    def _fill(self, page, locators: list, value: str, label: str, only_if_empty: bool = False) -> bool:
        for loc in locators:
            try:
                if not loc.count() or not loc.first.is_visible():
                    continue
                el = loc.first
                cur = el.input_value(timeout=1000)
                if cur.strip() == value.strip() or (only_if_empty and cur.strip()):
                    return True
                el.fill(value, timeout=3000)
                self.events.info(f"Filled {label}")
                return True
            except PW_ERRORS:
                continue
        return False

    def _fill_checkout(self, page, cand: Candidate) -> None:
        g = self.request.guest
        self._fill(page, [page.locator('input[name="name"]'), page.get_by_placeholder(re.compile("name", re.I)),
                          page.get_by_label(re.compile(r"\bname\b", re.I))], g.name_for(cand.index), "name")
        if g.email:
            self._fill(page, [page.locator('input[name="email"]'), page.locator('input[type="email"]'),
                              page.get_by_placeholder(re.compile("e-?mail", re.I))], g.email, "email")
        self._fill(page, [page.locator('input[type="tel"]:not(#otpMobile)'), page.locator('input[name="mobile"]'),
                          page.locator('input[name="phone"]')], g.phone, "mobile", only_if_empty=True)
        if g.notes:
            self._fill(page, [page.locator("textarea"), page.get_by_placeholder(re.compile("request|note|instruction", re.I))],
                       g.notes, "special requests")
        # House-rules checkbox(es): known ids first, then any checkbox whose label reads like consent.
        boxes = page.locator('input[name="readNotes"], #rulesCheck')
        if not boxes.count():
            boxes = page.locator('input[type="checkbox"]')
        for i in range(min(boxes.count(), 6)):
            cb = boxes.nth(i)
            try:
                label = cb.evaluate("""el => ((el.labels && el.labels[0] && el.labels[0].innerText) ||
                                              (el.closest('label, div') || el).innerText || '')""")
                if not re.search(r"read|agree|accept|rules|terms|notes|polic|understand|instruction", label, re.I) \
                        and boxes.count() > 1:
                    continue
                if not cb.is_checked():
                    try:
                        cb.check(timeout=1500)
                    except PW_ERRORS:
                        cid = cb.get_attribute("id")
                        (page.locator(f'label[for="{cid}"]') if cid else cb).first.click(force=True, timeout=1500)
                    self.events.info("Ticked the house-rules checkbox")
            except PW_ERRORS:
                continue

    # ---- OTP ---------------------------------------------------------------
    @property
    def _wants_sms(self) -> bool:
        r = self.request
        ch = (r.otp_channel or "auto").lower()
        if r.guest.country_code.replace(" ", "") != "+91":
            return False                      # AirMenus only offers WhatsApp outside India
        return ch == "sms" or (ch == "auto" and bool({"imessage", "webhook"} & {s.lower() for s in r.otp_sources}))

    def _fill_mobile(self, page) -> None:
        g = self.request.guest
        inp = page.locator("#otpMobile, input[type='tel']:not([aria-label^='OTP digit'])").first
        try:
            inp.wait_for(state="visible", timeout=5000)        # bottom sheet slides in
            if g.country_code.replace(" ", "") != "+91":
                self.events.warn(f"Pick {g.country_code} in the country-code dropdown yourself.")
            if re.sub(r"\D", "", inp.input_value()) != g.phone:
                inp.fill(g.phone)
                if re.sub(r"\D", "", inp.input_value()) != g.phone:
                    inp.fill("")
                    inp.press_sequentially(g.phone, delay=30)
            self.events.info(f"Mobile filled: {g.masked_phone}")
        except PW_ERRORS:
            self.events.warn("Couldn't fill the mobile number; please type it in Chrome.")

    def _otp_channel_text(self, page) -> str:
        try:
            body = page.locator("body").inner_text(timeout=1500)
        except PW_ERRORS:
            return ""
        m = re.search(r"OTP to your (\w+)", body, re.I)
        return m.group(1) if m else ""

    def _send_otp(self, page) -> None:
        """Press SEND OTP, wait for the code boxes, and switch WhatsApp → SMS if an SMS reader is set up."""
        INBOX.arm()
        page.get_by_role("button", name=re.compile(r"send\s*otp", re.I)).first.click()
        try:
            page.locator(OTP_BOX).first.wait_for(state="visible", timeout=12000)
        except PW_TIMEOUTS:
            if self._state(page) in ("checkout", "payment", "success"):
                return                                   # no code needed after all
            self.events.warn("Didn't see the OTP boxes yet; check Chrome.")
            return
        channel = self._otp_channel_text(page) or "WhatsApp"
        if self._wants_sms and channel.lower() == "whatsapp":
            btn = page.get_by_role("button", name=re.compile(r"send otp on sms instead", re.I)).first
            try:
                btn.wait_for(state="visible", timeout=4000)
                for _ in range(40):
                    if btn.is_enabled():
                        break
                    page.wait_for_timeout(100)
                INBOX.arm()                               # the WhatsApp code is void once SMS is sent
                btn.click()
                for _ in range(40):
                    page.wait_for_timeout(200)
                    channel = self._otp_channel_text(page) or channel
                    if channel.lower() == "sms":
                        break
            except PW_ERRORS:
                self.events.warn("Couldn't switch the OTP to SMS; it went to WhatsApp.")
        self.events.ok(f"OTP sent on {channel} to {self.request.guest.masked_phone}.")

    def _type_otp(self, page, code: str, source: str) -> None:
        boxes = page.locator(OTP_BOX)
        n = boxes.count()
        if not n:
            self.events.warn(f"Got OTP from {source} but there are no OTP boxes on screen.")
            return
        code = code[:n] if n > 1 else code

        def gone() -> bool:          # the site verified the code and moved on
            try:
                return boxes.count() == 0 or self._state(page) not in ("otp", None)
            except PW_ERRORS:
                return True

        def current() -> Optional[str]:
            try:
                return "".join(boxes.nth(i).input_value(timeout=500) for i in range(n))
            except PW_ERRORS:
                return None
        try:
            boxes.first.click(timeout=2000)
            boxes.first.fill(code, timeout=2000)          # the site spreads a pasted code over all boxes
            page.wait_for_timeout(250)
            if not gone() and current() not in (code, None):
                for i in range(n):
                    boxes.nth(i).fill("", timeout=500)
                boxes.first.click(timeout=1000)
                page.keyboard.type(code, delay=60)
            self.events.ok(f"Typed the OTP from {source}.")
            for _ in range(6):                            # the site verifies once all boxes are filled
                if gone():
                    return
                page.wait_for_timeout(200)
            verify = page.get_by_role("button", name=re.compile(r"verify otp", re.I)).first
            if verify.count() and verify.is_visible() and verify.is_enabled():
                verify.click(timeout=1500)
        except PW_ERRORS as e:
            if gone():
                self.events.ok(f"Typed the OTP from {source}.")
                return
            self.events.warn(f"Couldn't type the OTP ({str(e).splitlines()[0]}); please enter {code} in Chrome.")

    def _otp_tick(self, page) -> None:
        got = INBOX.poll()
        if got:
            self._type_otp(page, *got)
            return
        try:
            alert = page.locator('[role="alert"]').first
            if alert.count() and alert.is_visible():
                msg = alert.inner_text(timeout=500).strip()
                if msg and OTP_ERR_RE.search(msg) and msg != getattr(self, "_last_otp_err", ""):
                    self._last_otp_err = msg
                    self.events.warn(f"Site says: {msg}. Send me the right code (or tap Resend OTP in Chrome for a new one).")
        except PW_ERRORS:
            pass

    def _otp_flow(self, page, prompt: str, done_when: Callable[[], bool]) -> str:
        self._send_otp(page)
        if done_when():
            return "condition"
        return self.handoff.wait(page, "otp", prompt, done_when=done_when, timeout=900,
                                 on_tick=lambda: self._otp_tick(page))

    def _handle_otp(self, page) -> Optional[AttemptOutcome]:
        self._fill_mobile(page)
        if self.request.dry_run:
            page.wait_for_timeout(700)
            shot = capture(page, "dry-run-otp-step")
            return AttemptOutcome("dry_run", f"Reached the OTP step with everything filled (OTP not sent). {shot or ''}")
        after = ("checkout", "payment", "booked_out", "success")
        res = self._otp_flow(
            page, "OTP sent. Type it here and press Enter (or forward it / enter it in Chrome). "
                  "I'll verify it and carry on to payment.",
            done_when=lambda: self._state(page) in after)
        if res == "aborted":
            return AttemptOutcome("fatal", "Aborted")
        if res in ("user", "timeout") and self._state(page) not in after:
            return AttemptOutcome("handoff", "You took over at the OTP step.")
        return None

    # ---- payment -----------------------------------------------------------
    def is_confirmed(self, page) -> bool:
        return self._state(page) == "success" and not self._payment_open(page)

    def _at_payment(self, page, cand: Candidate, stop: bool) -> AttemptOutcome:
        if stop:
            shot = capture(page, f"held-{cand.index + 1}-payment")
            return AttemptOutcome("ready", f"{cand.label} is at the payment screen ({shot or 'tab open'})")
        return self._handle_payment(page)

    def _handle_payment(self, page) -> AttemptOutcome:
        capture(page, "payment-screen")
        res = self.handoff.wait(
            page, "payment", "Payment screen is open: check date, time and seats, then pay in Chrome.",
            done_when=lambda: self.is_confirmed(page))
        if res == "aborted":
            return AttemptOutcome("fatal", "Aborted")
        if res == "condition":
            return AttemptOutcome("confirmed", "Booking submitted; the restaurant's confirmation page is showing.")
        return AttemptOutcome("handoff", "Handed over at the payment screen.")

    def _after_continue(self, page, cand: Candidate, stop: bool) -> AttemptOutcome:
        st = self._wait_state(page, 15)
        if st == "otp":
            out = self._handle_otp(page)
            if out:
                return out
            st = self._wait_state(page, 10)
        if st == "booked_out":
            self._modify_booking(page)
            return AttemptOutcome("sold_out", f"{cand.label} got booked out at checkout")
        if st == "payment":
            return self._at_payment(page, cand, stop)
        if st == "success":
            return AttemptOutcome("confirmed", "Booking confirmed.")
        if st != "checkout":
            shot = capture(page, "unknown-after-continue")
            return AttemptOutcome("retry", f"Unexpected screen after CONTINUE ({shot})")

        self._fill_checkout(page, cand)
        if self._state(page) == "booked_out":
            self._modify_booking(page)
            return AttemptOutcome("sold_out", f"{cand.label} got booked out at checkout")
        if self.request.dry_run:
            shot = capture(page, "dry-run-checkout")
            return AttemptOutcome("dry_run", f"Checkout filled; stopped before PROCEED. {shot or ''}")
        if not self.request.proceed_to_payment:
            if stop:
                return AttemptOutcome("ready", f"{cand.label}: checkout filled, waiting for you to PROCEED")
            res = self.handoff.wait(page, "review", "Checkout is filled. Review it and click PROCEED yourself.",
                                    done_when=lambda: self._state(page) in ("payment", "success"))
            if self._state(page) == "payment":
                return self._handle_payment(page)
            return AttemptOutcome("fatal" if res == "aborted" else "handoff", "Handed over at checkout review.")

        # The reference bot (recorded on the live site) uses button.Checkout_continue_btn__…; its label
        # may change, so try the class first, then the text.
        proceed = page.locator('button[class*="Checkout_continue_btn"]')
        if not proceed.count():
            proceed = page.get_by_role("button", name=re.compile(r"^\s*(proceed|continue to pay|pay)", re.I))
        if not proceed.count():
            proceed = page.locator('button[class*="continue_btn"]')
        proceed.first.click(timeout=15000)       # waits for it to enable (house-rules box ticked)
        self.events.step("Clicked PROCEED, waiting for the payment screen…")
        st = self._wait_state(page, 25, want=("payment", "booked_out", "success"))
        if st == "booked_out":
            self._modify_booking(page)
            return AttemptOutcome("sold_out", f"{cand.label} got booked out after PROCEED")
        if st == "payment":
            return self._at_payment(page, cand, stop)
        if st == "success":
            return AttemptOutcome("confirmed", "Booking confirmed (no payment needed).")
        shot = capture(page, "after-proceed")
        if stop:
            return AttemptOutcome("ready", f"{cand.label}: unrecognised screen after PROCEED, check this tab ({shot})")
        res = self.handoff.wait(page, "review", "Couldn't recognise the screen after PROCEED. Please check Chrome.",
                                done_when=lambda: self._state(page) == "success")
        return AttemptOutcome("confirmed" if res == "condition" else "handoff", f"Manual check needed ({shot})")

    # ---------------------------------------------------------------- one attempt
    def attempt(self, page, cand: Candidate, stop_at_payment: bool = False) -> AttemptOutcome:
        req = self.request
        who = f"{cand.guests} guests" if cand.guests else f"{req.party_size} guests"
        self.events.step(f"Trying {cand.label} ({who}) on {req.date:%a %d %b}")
        try:
            page.goto(self.order_url, wait_until="domcontentloaded")
            self._wait_order_ready(page)
            st = self._select_date(page, req.date)
            if st != "ok":
                return AttemptOutcome("not_open", f"{req.date:%d %b} is {'not open yet' if st == 'disabled' else 'not on the calendar'}")

            titles = [cand.seating] if cand.seating else self._page_group_titles(page)
            opened = False
            for title in titles:
                if self._open_group(page, title):
                    opened = True
                    cand.seating = cand.seating or title
                    break
            if not opened:
                return AttemptOutcome("retry", f"Couldn't open seating '{cand.seating}'")

            res, msg = self._pick_time(page, cand)
            if res != "ok":
                return AttemptOutcome("sold_out", msg)

            target = cand.counter_target or cand.guests or req.party_size
            got = self._set_counter(page, target)
            if got is not None and got != target:
                return AttemptOutcome("sold_out", f"Counter stopped at {got} (wanted {target}): not enough seats")
            if got is not None:
                self.events.info(f"Guest counter set to {got}")

            if not self._click_continue(page):
                capture(page, "continue-disabled")
                return AttemptOutcome("retry", "CONTINUE was disabled")
            return self._after_continue(page, cand, stop_at_payment)
        except PW_ERRORS as e:
            shot = capture(page, f"error-{cand.label}")
            first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            return AttemptOutcome("retry", f"{first} ({shot})")

    # ---------------------------------------------------------------- pre-login
    def login(self, page) -> bool:
        """Walk to the phone-verification modal on any open date and do the OTP once.

        The token lands in localStorage for bookings.airmenus.in, shared by every AirMenus
        restaurant, so later bookings (and drops) skip the OTP step. Never books anything.
        """
        page.goto(self.order_url, wait_until="domcontentloaded")
        self._wait_order_ready(page)
        if self._auth_state(page).get("access"):
            self.events.ok("Already logged in to AirMenus.")
            return True
        cfg = self.api.config(fresh=True)
        today = now_ist().date()
        pick = None
        for i in range(0, 30):
            d = today + timedelta(days=i)
            if self.api.date_bookable(d, cfg)[0] and self.api.groups(d, cfg):
                pick = d
                break
        if not pick:
            self.events.error("This restaurant has no open dates right now. Log in through any open AirMenus "
                              "restaurant instead: --via https://bookings.airmenus.in/katana/order")
            return False
        groups = self.api.groups(pick, cfg)
        if self._select_date(page, pick) != "ok":
            self.events.error("Couldn't select an open date for login.")
            return False
        for g in groups:
            if not self._open_group(page, g.title):
                page.goto(self.order_url); self._wait_order_ready(page); self._select_date(page, pick)
                continue
            slot = next((s for s in self._read_slots(page) if not s["sold"] and (s["left"] is None or s["left"] >= g.min_pax)), None)
            if not slot:
                page.go_back(); self._wait_order_ready(page); self._select_date(page, pick)
                continue
            slot["loc"].click()
            self._set_counter(page, g.min_pax)
            if not self._click_continue(page):
                continue
            st = self._wait_state(page, 12, want=("otp", "checkout"))
            if st == "checkout":
                self.events.ok("No OTP asked: already logged in.")
                page.goto(self.order_url)
                return True
            if st != "otp":
                break
            self._fill_mobile(page)
            res = self._otp_flow(page, "Type the OTP here and press Enter (or enter it in Chrome) to log in. "
                                       "Nothing will be booked.",
                                 done_when=lambda: bool(self._auth_state(page).get("access")))
            ok = bool(self._auth_state(page).get("access"))
            page.goto(self.order_url)
            if ok:
                self.events.ok("Logged in. This browser profile now skips the OTP on AirMenus.")
            else:
                self.events.error(f"Login not detected ({res}).")
            return ok
        self.events.error("Couldn't reach the phone-verification step for login.")
        return False
