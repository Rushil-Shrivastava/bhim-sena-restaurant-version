"""End-to-end: the real engine + real Chrome + the local AirMenus copy (tests/e2e/mock_site.py).

Each test walks the whole journey a real run takes: link → plan → Chrome → date → seating →
time → guest counter → OTP (sent, received, typed) → checkout form → PROCEED → payment screen
→ "you" pay → confirmation detected.
"""
import socket
import time as _time
from datetime import datetime, time, timedelta

import pytest

from engine import BookingEngine
from models import BookingRequest, GuestInfo, Status
from tests.e2e.mock_site import MockAirMenus, TestHandoff, pick_date
from utils.events import EventBus
from utils.timeparse import IST

pytestmark = pytest.mark.e2e
NAME, PHONE, EMAIL = "Asha Rao", "9876543210", "asha@example.com"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def site(tmp_path):
    made = []

    def make(fixture="katana_config.json", brand="katana", **kw):
        m = MockAirMenus(fixture, brand, profile_dir=tmp_path / f"profile{len(made)}", **kw).apply()
        made.append(m)
        return m
    yield make
    for m in made:
        m.restore()


def webhook_for(mock):
    port = free_port()
    mock.webhook = f"http://127.0.0.1:{port}/otp?token=t0k&text="
    return {"otp_sources": ["terminal", "webhook"], "otp_webhook_port": port, "otp_webhook_token": "t0k"}


def run(mock, d, times, party, **kw):
    guest = GuestInfo(NAME, PHONE, email=EMAIL, notes="Birthday", extra_names=kw.pop("extra_names", []))
    req = BookingRequest(url=mock.url, date=d, times=times, party_size=party, guest=guest,
                         headless=True, **{"rounds": 2, **kw})
    ev = EventBus(echo=True)
    h = TestHandoff(ev, mock)
    res = BookingEngine(req, ev, h, profile_dir=mock.profile_dir).run()
    return res, h


def test_single_booking_otp_by_sms_webhook_then_pay(site):
    m = site()
    d = pick_date(m, "Table for 4", "21:30")
    res, h = run(m, d, [time(21, 30)], 4, **webhook_for(m))
    assert res.status is Status.CONFIRMED, res.message
    assert m.otp_sends == ["whatsapp", "sms"]           # switched to SMS so the forwarder could read it
    [b] = m.paid()
    assert (b["group"], b["time"], b["count"], b["date"]) == ("Table for 4", "21:30", 4, d.isoformat())
    assert (b["name"], b["email"], b["phone"], b["notes"], b["rules"]) == (NAME, EMAIL, PHONE, "Birthday", True)
    assert b["created_at"] < m.user_paid_at              # held first, paid after the alert
    assert h.kinds == ["otp", "payment"]


def test_scheduled_drop_fires_when_restaurant_opens(site):
    drop = datetime.now(IST) + timedelta(seconds=6)
    opens_at = drop.timestamp() + 1.5                     # restaurant flips open 1.5 s late
    m = site(logged_in=PHONE, is_open=lambda: _time.time() >= opens_at)
    d = pick_date(m, "Community Seating", "21:30")
    res, _ = run(m, d, [time(21, 30)], 6, drop_time=drop)
    assert res.status is Status.CONFIRMED, res.message
    [b] = m.paid()
    assert b["created_at"] >= opens_at and b["count"] == 6 and b["group"] == "Community Seating"
    assert m.otp_sends == []                              # logged-in profile: no OTP at all


def test_big_group_split_into_two_tabs_paid_only_after_both_held(site):
    m = site()
    d = pick_date(m, "Community Seating", "21:30")
    res, h = run(m, d, [time(21, 30)], 10, extra_names=["Vikram Shah"], **webhook_for(m))
    assert res.status is Status.CONFIRMED, res.message
    got = sorted((b["group"], b["count"], b["name"]) for b in m.paid())
    assert got == [("Community Seating", 8, NAME), ("Table for 2", 2, "Vikram Shah")]
    assert m.otp_sends == ["whatsapp", "sms"]             # one OTP; the second tab reused the login
    assert max(b["created_at"] for b in m.paid()) < m.user_paid_at
    assert h.kinds == ["otp", "payment"]


def test_slot_sold_out_on_page_falls_back_to_next_seating(site):
    m = site(logged_in=PHONE, ui_sold_out={("Table for 4", "21:30")})
    d = pick_date(m, "Community Seating", "21:30")
    res, _ = run(m, d, [time(21, 30)], 4)
    assert res.status is Status.CONFIRMED, res.message
    [b] = m.paid()
    assert (b["group"], b["count"]) == ("Community Seating", 4)


def test_booked_out_at_checkout_modifies_and_takes_next_option(site):
    m = site(logged_in=PHONE, booked_out_once=1)
    d = pick_date(m, "Community Seating", "21:30")
    res, _ = run(m, d, [time(21, 30)], 2)
    assert res.status is Status.CONFIRMED, res.message
    [b] = m.paid()
    assert b["group"] == "Community Seating"              # Table for 2 got grabbed at checkout


def test_split_partial_when_rest_cannot_be_seated(site):
    m = site(logged_in=PHONE, ui_sold_out={("Table for 2", "21:30")})
    d = pick_date(m, "Community Seating", "21:30")
    res, _ = run(m, d, [time(21, 30)], 10, rounds=1)
    assert res.status is Status.PARTIAL, res.message
    assert [(b["group"], b["count"]) for b in m.paid()] == [("Community Seating", 8)]
    assert "8 of 10" in res.message


def test_naru_table_counts_tables_not_guests(site):
    m = site("naru_config.json", "eatnaru", logged_in=PHONE)
    d = pick_date(m, "TABLE - 1 (Seats 6)", "20:30")
    res, _ = run(m, d, [time(20, 30)], 6)
    assert res.status is Status.CONFIRMED, res.message
    [b] = m.paid()
    assert b["group"].startswith("TABLE") and b["count"] == 1


def test_dry_run_sends_no_otp_and_books_nothing(site):
    m = site()
    d = pick_date(m, "Table for 4", "21:30")
    res, _ = run(m, d, [time(21, 30)], 4, dry_run=True)
    assert res.status is Status.DRY_RUN_OK, res.message
    assert m.otp_sends == [] and m.bookings == {}


def test_login_command_logs_in_without_booking(site):
    m = site()
    req = BookingRequest(url=m.url, date=m.today, times=[time(20, 0)], party_size=1,
                         guest=GuestInfo("-", PHONE), headless=True, **webhook_for(m))
    ev = EventBus(echo=True)
    ok = BookingEngine(req, ev, TestHandoff(ev, m), profile_dir=m.profile_dir).login()
    assert ok and m.otp_sends == ["whatsapp", "sms"] and m.bookings == {}
