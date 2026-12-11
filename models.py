"""Shared data types for the reservation agent."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date as Date, datetime, time
from enum import Enum
from typing import Any, Literal, Optional


@dataclass
class GuestInfo:
    name: str
    phone: str                 # national number, digits only (e.g. "9876543210")
    country_code: str = "+91"
    email: str = ""
    notes: str = ""            # special requests / occasion / dietary notes
    extra_names: list[str] = field(default_factory=list)   # names for 2nd, 3rd… booking of a split party

    @property
    def e164(self) -> str:
        return f"{self.country_code}{self.phone}"

    @property
    def masked_phone(self) -> str:
        return f"{self.country_code} ******{self.phone[-4:]}" if len(self.phone) >= 4 else "***"

    def name_for(self, booking_index: int) -> str:
        if booking_index > 0 and booking_index - 1 < len(self.extra_names):
            return self.extra_names[booking_index - 1]
        return self.name


@dataclass
class BookingRequest:
    url: str                                   # Google share/Maps link or direct booking URL
    date: Date
    times: list[time]                          # ordered preferences
    party_size: int
    guest: GuestInfo
    seating: list[str] = field(default_factory=list)   # seating keywords in preference order ("table", "bar")
    flexible_times: bool = False               # also try other slots on that date, nearest first
    drop_time: Optional[datetime] = None       # tz-aware; wait until then before attempting
    drop_auto: bool = False                    # use the drop time the restaurant announces (if not open yet)
    rounds: int = 5                            # retry rounds over all options
    watch_minutes: float = 0                   # keep watching for cancellations after sell-out
    dry_run: bool = False                      # stop before SEND OTP / PROCEED / final submit
    proceed_to_payment: bool = True            # click PROCEED to reach the payment screen
    auto_confirm_free: bool = False            # generic sites: submit if no payment/OTP is required
    headless: bool = False
    # --- big parties -------------------------------------------------------
    split: str = "auto"                        # auto: split into several bookings when needed | never
    max_bookings: int = 3                      # most bookings one party may be split into
    party_split: list[int] = field(default_factory=list)   # force sizes, e.g. [4, 2]
    # --- OTP ---------------------------------------------------------------
    otp_sources: list[str] = field(default_factory=lambda: ["terminal"])   # terminal | imessage | webhook
    otp_channel: str = "auto"                  # whatsapp | sms | auto (sms if imessage is a source)
    otp_webhook_port: int = 8766
    otp_webhook_token: str = ""

    def describe(self) -> str:
        times = ", ".join(t.strftime("%I:%M %p") for t in self.times) or "any"
        seat = f" | seating: {', '.join(self.seating)}" if self.seating else ""
        split = f" | split {'+'.join(map(str, self.party_split))}" if self.party_split else ""
        return (f"{self.date:%a %d %b %Y} | {self.party_size} guests{split} | times: {times}{seat}"
                f" | {self.guest.name} {self.guest.masked_phone}")


class Status(str, Enum):
    HANDED_OFF = "handed_off"      # bot reached OTP/payment; the user finished it
    CONFIRMED = "confirmed"        # booking confirmed on-page
    PARTIAL = "partial"            # split party: only some of the bookings could be held
    DRY_RUN_OK = "dry_run_ok"      # rehearsal reached the stop point
    SOLD_OUT = "sold_out"
    NOT_OPEN = "not_open"
    FAILED = "failed"
    ABORTED = "aborted"


@dataclass
class RestaurantInfo:
    input_url: str
    name: Optional[str] = None
    address: Optional[str] = None
    website: Optional[str] = None
    booking_url: Optional[str] = None
    platform: Optional[str] = None
    redirect_chain: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Candidate:
    """One booking: a time, optionally a specific seating option, and how many guests it covers."""
    time: Optional[time]
    seating: Optional[str] = None
    counter_target: Optional[int] = None   # value to set on the guest counter (tables count as 1)
    guests: int = 0                        # guests this booking covers
    note: str = ""
    index: int = 0                         # position within a split option (0 = first booking)

    @property
    def label(self) -> str:
        s = self.time.strftime("%I:%M %p") if self.time else "any time"
        g = f" ×{self.guests}" if self.guests else ""
        return f"{s} @ {self.seating}{g}" if self.seating else f"{s}{g}"


@dataclass
class Option:
    """Everything needed to seat the whole party: one booking, or several at the same time."""
    bookings: list[Candidate]
    note: str = ""

    @property
    def is_split(self) -> bool:
        return len(self.bookings) > 1

    @property
    def time(self) -> Optional[time]:
        return self.bookings[0].time if self.bookings else None

    @property
    def guests(self) -> int:
        return sum(b.guests for b in self.bookings)

    @property
    def label(self) -> str:
        if not self.is_split:
            return self.bookings[0].label
        t = self.time.strftime("%I:%M %p") if self.time else "any time"
        return f"{t} @ " + " + ".join(f"{b.seating or 'booking'} ×{b.guests}" for b in self.bookings)


OutcomeKind = Literal["handoff", "confirmed", "ready", "partial", "dry_run", "sold_out", "retry", "not_open", "fatal"]


@dataclass
class AttemptOutcome:
    kind: OutcomeKind      # "ready" = reached the payment screen and stopped there (split bookings)
    message: str = ""


@dataclass
class Preflight:
    ok: bool = True
    is_open: Optional[bool] = None             # None = unknown without a browser
    options: list[Option] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    suggested_drop: Optional[datetime] = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class BookingResult:
    status: Status
    message: str
    restaurant: Optional[RestaurantInfo] = None
    option: Optional[Option] = None
    screenshots: list[str] = field(default_factory=list)
