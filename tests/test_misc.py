from datetime import date, time

import pytest

from adapters import pick_adapter
from adapters.generic_dom import Guard
from config import ConfigError, normalize_phone
from models import BookingRequest, GuestInfo
from resolver import detect_platform, unwrap_google


@pytest.mark.parametrize("raw,expected", [
    ("+91 98765-43210", ("+91", "9876543210")), ("09876543210", ("+91", "9876543210")),
    ("919876543210", ("+91", "9876543210")), ("9876543210", ("+91", "9876543210")),
    ("0091 9876543210", ("+91", "9876543210")),
])
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw) == expected


def test_normalize_phone_other_country():
    assert normalize_phone("+44 7700 900123", "+44") == ("+44", "7700900123")
    with pytest.raises(ConfigError):
        normalize_phone("12345")


def test_platform_detection_and_adapter_choice():
    assert detect_platform("https://bookings.airmenus.in/eatnaru/order") == "airmenus"
    assert detect_platform("https://www.sevenrooms.com/reservations/foo") == "sevenrooms"
    assert pick_adapter("https://bookings.airmenus.in/katana/order").platform == "airmenus"
    assert pick_adapter("https://www.eazydiner.com/bengaluru/x").platform == "eazydiner"
    assert pick_adapter("https://example-restaurant.com/").platform == "generic"


def test_unwrap_google():
    assert unwrap_google("https://www.google.com/url?q=https://x.com/book&sa=U") == "https://x.com/book"


def _req(**kw):
    return BookingRequest(url="x", date=date(2026, 12, 19), times=[time(20, 0)], party_size=2,
                          guest=GuestInfo("A", "9876543210"), **kw)


def test_guard_never_pays():
    g = Guard(_req())
    assert g.check("Pay ₹1,000", False).startswith("BLOCKED")
    assert g.check("Verify and Pay", False).startswith("BLOCKED")
    assert g.check("Proceed to pay", True) is None            # reaching the payment screen is OK


def test_guard_final_submit_policy():
    assert Guard(_req()).check("Confirm booking", True).startswith("BLOCKED")
    assert Guard(_req(auto_confirm_free=True)).check("Confirm booking", True) is None
    assert Guard(_req(dry_run=True, auto_confirm_free=True)).check("Reserve", False).startswith("BLOCKED")


def test_guard_otp():
    assert Guard(_req()).check("SEND OTP", True) is None
    assert Guard(_req(dry_run=True)).check("SEND OTP", True).startswith("BLOCKED")
    assert Guard(_req(dry_run=True)).check("Proceed to pay", False).startswith("BLOCKED")
