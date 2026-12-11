"""Adapter contract. An adapter knows one booking platform.

Lifecycle used by the engine:
    preflight()               - no browser: validate the request, compute options (one booking, or a
                                split into several for big parties), detect drop time
    warm_up(page)             - browser open: load page, check login state, accept cookie banners
    is_open()                 - cheap check (API) used while polling for a drop; None = unknown
    refresh_options()         - before each round; may drop sold-out options using cheap API data
    attempt(page, candidate)  - drive the UI for one booking up to OTP/payment handoff. With
                                stop_at_payment=True (split parties) it stops at the payment screen
                                and returns "ready" so the next booking can be grabbed in another tab
    replan(...)               - after one booking of a split falls through, another way to seat the rest
    is_confirmed(page)        - is this tab showing the restaurant's confirmation?
"""
from __future__ import annotations

import re
import threading
from abc import ABC, abstractmethod
from datetime import time
from typing import ClassVar, Optional

from models import AttemptOutcome, BookingRequest, Candidate, Option, Preflight, RestaurantInfo
from utils.events import EventBus
from utils.hitl import Handoff


class BookingAdapter(ABC):
    platform: ClassVar[str] = "unknown"
    url_patterns: ClassVar[tuple[re.Pattern, ...]] = ()
    #: deterministic adapters are fast and don't need an LLM
    deterministic: ClassVar[bool] = True

    def __init__(self, info: RestaurantInfo, request: BookingRequest, events: EventBus,
                 handoff: Handoff, abort: Optional[threading.Event] = None):
        self.info = info
        self.request = request
        self.events = events
        self.handoff = handoff
        self.abort = abort or threading.Event()
        self.url = info.booking_url or info.input_url

    @classmethod
    def matches(cls, url: str) -> bool:
        return any(p.search(url or "") for p in cls.url_patterns)

    def default_options(self) -> list[Option]:
        """One option per preferred time; the user's split (e.g. 4+2) if they gave one."""
        r = self.request
        sizes = r.party_split or [r.party_size]
        times = r.times or [None]
        return [Option([Candidate(t, guests=n, index=i) for i, n in enumerate(sizes)],
                       "your split" if len(sizes) > 1 else "") for t in times]

    def preflight(self) -> Preflight:
        return Preflight(options=self.default_options())

    def warm_up(self, page) -> None:
        page.goto(self.url, wait_until="domcontentloaded")

    def is_open(self) -> Optional[bool]:
        return None

    def refresh_options(self, options: list[Option]) -> list[Option]:
        return options

    def replan(self, t: Optional[time], guests: int, held: list[Candidate], failed: Candidate) -> list[Option]:
        return []

    def is_confirmed(self, page) -> bool:
        return False

    @abstractmethod
    def attempt(self, page, candidate: Candidate, stop_at_payment: bool = False) -> AttemptOutcome: ...

    def login(self, page) -> bool:
        """Optional: pre-authenticate (e.g. OTP) ahead of a drop. Returns True when logged in."""
        self.events.warn(f"{self.platform}: no separate login flow; you'll log in during checkout.")
        return False
