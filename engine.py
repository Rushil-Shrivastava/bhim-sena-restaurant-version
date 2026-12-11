"""Orchestrates a booking: resolve → pick adapter → preflight → (wait for drop) → attempt
rounds with backoff → human handoff → result. Shared by the CLI and the web dashboard."""
from __future__ import annotations

import random
import threading
import time
from pathlib import Path
from typing import Optional

from adapters import pick_adapter
from adapters.base import BookingAdapter
from models import AttemptOutcome, BookingRequest, BookingResult, Candidate, Option, Preflight, RestaurantInfo, Status
from resolver import resolve
from scheduler import wait_until
from utils.events import EventBus
from utils.hitl import Handoff
from utils.osdeps import keep_awake
from utils.otp import OtpSources
from utils.stealth import BrowserSession, PW_ERRORS, launch
from utils.timeparse import now_ist

OPEN_POLL_S = 0.5          # API polling interval right after the drop
OPEN_WAIT_MAX_S = 15 * 60  # give up waiting for the restaurant to flip open after this


class BookingEngine:
    def __init__(self, request: BookingRequest, events: EventBus, handoff: Handoff,
                 abort: Optional[threading.Event] = None, profile_dir: Optional[Path] = None,
                 browser_engine: str = "auto", adapter_name: Optional[str] = None):
        self.req = request
        self.ev = events
        self.handoff = handoff
        self.abort = abort or handoff.abort
        self.profile_dir = profile_dir
        self.browser_engine = browser_engine
        self.adapter_name = adapter_name
        self.info: Optional[RestaurantInfo] = None
        self.adapter: Optional[BookingAdapter] = None
        self.preflight: Optional[Preflight] = None
        self.session: Optional[BrowserSession] = None

    # ------------------------------------------------------------------ planning (no browser)
    def plan(self) -> Preflight:
        self.ev.status("resolving", self.req.url)
        self.info = resolve(self.req.url, self.ev)
        target = self.info.booking_url or self.req.url
        cls = pick_adapter(target, self.adapter_name)
        self.adapter = cls(self.info, self.req, self.ev, self.handoff, self.abort)
        pf = self.adapter.preflight()
        self.ev.info(f"Restaurant: {self.info.name or '?'} | platform: {cls.platform} | {target}")
        self.preflight = pf
        for m in pf.messages:
            self.ev.info(m)
        for w in pf.warnings:
            self.ev.warn(w)
        for g in pf.details.get("groups", []):
            self.ev.debug(f"seating: {g}")
        if pf.options:
            self.ev.info("Plan: " + " → ".join(o.label for o in pf.options[:8])
                         + (" …" if len(pf.options) > 8 else ""))
        self.ev.publish("preflight", restaurant=self.info.to_dict(), platform=cls.platform,
                        ok=pf.ok, is_open=pf.is_open, messages=pf.messages, warnings=pf.warnings,
                        options=[o.label for o in pf.options],
                        suggested_drop=pf.suggested_drop.isoformat() if pf.suggested_drop else None,
                        details=pf.details)
        self.ev.status("planned", self.info.name or "")
        return pf

    # ------------------------------------------------------------------ browser
    def _open_browser(self) -> None:
        if self.session:
            return
        self.ev.status("browser", "launching Chrome")
        self.session = launch(self.profile_dir, headless=self.req.headless, engine=self.browser_engine)
        self.ev.info(f"Chrome up ({self.session.engine}).")
        try:
            self.adapter.warm_up(self.session.page)   # type: ignore[union-attr]
        except PW_ERRORS as e:
            self.ev.warn(f"Warm-up hiccup: {str(e).splitlines()[0]}")

    def close(self) -> None:
        if self.session:
            self.session.close()
            self.session = None

    def _wait_for_open(self) -> None:
        """Right after the drop, poll the cheap 'is it open?' check before hammering the UI."""
        assert self.adapter
        if self.adapter.is_open() is not False:
            return
        self.ev.step("Not open yet. Polling every 0.5s for the restaurant to flip it open…")
        start, last = time.monotonic(), 0.0
        while time.monotonic() - start < OPEN_WAIT_MAX_S and not self.abort.is_set():
            state = self.adapter.is_open()
            if state is not False:
                self.ev.ok("It's open!")
                return
            if time.monotonic() - last > 15:
                last = time.monotonic()
                self.ev.info(f"…still closed ({int(time.monotonic() - start)}s after drop)")
            time.sleep(OPEN_POLL_S)
        self.ev.warn("Still not open per the API; trying the page anyway.")

    # ------------------------------------------------------------------ main
    def run(self) -> BookingResult:
        otp = OtpSources(self.req, self.ev)
        try:
            if not self.req.dry_run:
                otp.start()
            with keep_awake():                 # no sleeping while waiting for Monday 8 PM
                return self._run()
        except KeyboardInterrupt:
            self.abort.set()
            return BookingResult(Status.ABORTED, "Interrupted.", self.info)
        except Exception as e:     # last-resort: report, keep the browser for manual use
            self.ev.error(f"Unexpected error: {type(e).__name__}: {e}")
            return BookingResult(Status.FAILED, str(e), self.info)
        finally:
            otp.stop()
            self.ev.status("done")

    def _run(self) -> BookingResult:
        req = self.req
        self.ev.info(f"Request: {req.describe()}")
        pf = self.preflight or self.plan()
        if not pf.ok:
            return BookingResult(Status.FAILED, "; ".join(pf.warnings) or "Preflight failed", self.info)
        assert self.adapter

        drop = req.drop_time
        if drop is None and req.drop_auto:
            if pf.is_open:
                self.ev.ok("Already open: no need to wait for a drop.")
            elif pf.suggested_drop:
                drop = pf.suggested_drop
                self.ev.info(f"Using the restaurant's announced drop: {drop:%a %d %b %I:%M %p} IST")
            else:
                self.ev.warn("--drop auto: no announced drop time found; trying now.")
        elif drop is None and pf.is_open is False and not req.watch_minutes:
            hint = f" Next drop looks like {pf.suggested_drop:%a %d %b %I:%M %p} IST: use --drop auto." \
                if pf.suggested_drop else ""
            self.ev.warn(f"The date isn't open for booking right now.{hint}")

        if drop and drop > now_ist():
            self.ev.status("waiting", drop.isoformat())
            if not wait_until(drop, self.ev, self.abort, warmup=self._open_browser):
                self.close()
                return BookingResult(Status.ABORTED, "Aborted while waiting for the drop.", self.info)
            self._open_browser()
            self._wait_for_open()
        else:
            self._open_browser()

        result = self._attempt_loop(pf)
        page = self.session.page if self.session else None
        if page and result.status in (Status.FAILED, Status.SOLD_OUT, Status.NOT_OPEN) and not req.headless:
            self.handoff.wait(page, "info", f"{result.message} Chrome stays open if you want to try by hand.")
        self.close()
        return result

    def _attempt_loop(self, pf: Preflight) -> BookingResult:
        req, adapter = self.req, self.adapter
        assert adapter and self.session
        watch_until = time.monotonic() + req.watch_minutes * 60
        backoff = 1.0
        last_msg, saw_not_open = "No attempt made.", False
        rnd = 0
        while True:
            rnd += 1
            watching = rnd > req.rounds
            if watching and time.monotonic() > watch_until:
                break
            if self.abort.is_set():
                return BookingResult(Status.ABORTED, "Aborted.", self.info)
            self.ev.status("booking", f"round {rnd}" + (" (watching for cancellations)" if watching else ""))
            live = adapter.refresh_options(list(pf.options))
            if not live:
                last_msg = "Everything you asked for is sold out (per the live seat counts)."
                if rnd == 1 or not watching:
                    self.ev.warn(last_msg)
            not_open_this_round = False
            for opt in live:
                if self.abort.is_set():
                    return BookingResult(Status.ABORTED, "Aborted.", self.info)
                out = self._book_split(opt) if opt.is_split else adapter.attempt(self.session.page, opt.bookings[0])
                last_msg = out.message
                final = {"handoff": Status.HANDED_OFF, "confirmed": Status.CONFIRMED, "dry_run": Status.DRY_RUN_OK,
                         "partial": Status.PARTIAL}.get(out.kind)
                if final:
                    self.ev.ok(f"{opt.label}: {out.message}")
                    return BookingResult(final, out.message, self.info, opt)
                if out.kind == "fatal":
                    return BookingResult(Status.ABORTED if self.abort.is_set() else Status.FAILED,
                                         out.message, self.info, opt)
                if out.kind == "not_open":
                    self.ev.warn(out.message)
                    not_open_this_round = saw_not_open = True
                    break                       # same for every option; don't burn through them
                self.ev.warn(f"{opt.label}: {out.message}")

            if rnd >= req.rounds and not req.watch_minutes:
                break
            if not_open_this_round:
                delay = 1.0 + random.random() * 0.5      # drop may be seconds late: retry fast
            elif watching:
                delay = 20 + random.random() * 10
                self.ev.info(f"Watching for cancellations… next check in {delay:.0f}s")
            else:
                delay = backoff + random.random() * 0.5
                backoff = min(backoff * 2, 8)
            end = time.monotonic() + delay
            while time.monotonic() < end and not self.abort.is_set():
                time.sleep(0.1)

        if saw_not_open and "not open" in last_msg:
            return BookingResult(Status.NOT_OPEN, last_msg, self.info)
        return BookingResult(Status.SOLD_OUT if "sold" in last_msg.lower() or "left" in last_msg.lower()
                             or "booked out" in last_msg.lower() else Status.FAILED, last_msg, self.info)

    # ------------------------------------------------------------------ big parties
    def _book_split(self, opt: Option) -> AttemptOutcome:
        """Grab every booking of a split option, each in its own tab, stopping at the payment screen.

        Nothing is paid until all of them are held, so a half-seated party costs nothing. If one
        booking falls through, the remaining guests get one re-plan at the same time.
        """
        adapter, ctx = self.adapter, self.session.context      # type: ignore[union-attr]
        assert adapter
        self.ev.step(f"Split booking: {opt.label}")
        queue_: list[Candidate] = list(opt.bookings)
        held: list[tuple[object, Candidate]] = []
        replanned = False
        last = AttemptOutcome("retry", "nothing tried")
        i = 0
        while i < len(queue_):
            cand = queue_[i]
            page = self.session.page if not held and i == 0 else ctx.new_page()   # type: ignore[union-attr]
            self.ev.info(f"Booking {i + 1}/{len(queue_)}: {cand.label} under {self.req.guest.name_for(cand.index)}")
            last = adapter.attempt(page, cand, stop_at_payment=True)
            if last.kind in ("ready", "dry_run", "confirmed"):
                held.append((page, cand))
                self.ev.ok(f"Held booking {i + 1}/{len(queue_)}: {last.message}")
                i += 1
                continue
            if page is not self.session.page:                  # type: ignore[union-attr]
                try:
                    page.close()
                except PW_ERRORS:
                    pass
            if last.kind in ("fatal", "handoff", "not_open") or self.abort.is_set():
                break
            left = sum(c.guests for c in queue_[i:])
            alts = [] if replanned else adapter.replan(opt.time, left, [c for _, c in held], cand)
            if not alts:
                break
            replanned = True
            queue_ = queue_[:i] + alts[0].bookings
            self.ev.info(f"Re-planned the remaining {left}: {alts[0].label}")

        seated = sum(c.guests for _, c in held)
        if seated == 0 or last.kind in ("fatal", "not_open"):
            for page, _ in held:
                if page is not self.session.page:                # type: ignore[union-attr]
                    try:
                        page.close()
                    except PW_ERRORS:
                        pass
            return last if last.kind != "ready" else AttemptOutcome("retry", "split failed")
        summary = " + ".join(f"{c.label}" for _, c in held)
        if self.req.dry_run:
            return AttemptOutcome("dry_run", f"Rehearsed {len(held)} bookings in separate tabs: {summary}")

        total = self.req.party_size
        if seated < total:
            prompt = (f"Only {seated} of {total} guests could be held ({summary}); the other {total - seated} "
                      f"couldn't be seated at {opt.label.split(' @')[0]}. Pay in the open tab(s) to keep them, "
                      "or close them to let the seats go.")
            kind = "partial"
        else:
            prompt = (f"All {len(held)} bookings are held ({summary}). Pay in each Chrome tab "
                      "(each is a separate reservation and payment).")
            kind = "confirmed"
        pages = [p for p, _ in held]

        def all_done() -> bool:
            return all(adapter.is_confirmed(p) for p in pages)   # type: ignore[union-attr]

        res = self.handoff.wait(pages[0], "payment", prompt, done_when=all_done)
        if res == "aborted":
            return AttemptOutcome("fatal", "Aborted")
        if kind == "partial":
            return AttemptOutcome("partial", prompt)
        if res == "condition":
            return AttemptOutcome("confirmed", f"All {len(held)} bookings confirmed: {summary}")
        return AttemptOutcome("handoff", f"Handed over {len(held)} held bookings for payment: {summary}")

    # ------------------------------------------------------------------ pre-login
    def login(self) -> bool:
        self.plan()
        otp = OtpSources(self.req, self.ev)
        otp.start()
        self._open_browser()
        try:
            return self.adapter.login(self.session.page)   # type: ignore[union-attr]
        finally:
            otp.stop()
            self.close()


def summarize(result: BookingResult) -> str:
    icon = {Status.CONFIRMED: "✅", Status.HANDED_OFF: "🤝", Status.DRY_RUN_OK: "🧪", Status.SOLD_OUT: "😞",
            Status.NOT_OPEN: "⏳", Status.FAILED: "❌", Status.ABORTED: "⏹", Status.PARTIAL: "🌓"}[result.status]
    slot = f" [{result.option.label}]" if result.option else ""
    return f"{icon} {result.status.value}{slot}: {result.message}"
