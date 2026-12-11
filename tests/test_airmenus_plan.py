"""Planning logic against real AirMenus configs captured from the live API (Dec 2026)."""
import json
from datetime import date, datetime, time
from pathlib import Path

import adapters.airmenus as am
from adapters.airmenus import AirMenusAdapter, AirMenusAPI
from models import BookingRequest, GuestInfo, RestaurantInfo
from utils.events import EventBus
from utils.hitl import Handoff
from utils.timeparse import IST

FIX = Path(__file__).parent / "fixtures"


def make(url, cfg_file, party, times, seating=(), d=date(2026, 12, 19), flexible=False, monkeypatch=None, **kw):
    cfg = json.loads((FIX / cfg_file).read_text(encoding="utf-8"))
    monkeypatch.setattr(AirMenusAPI, "config", lambda self, fresh=False: cfg)
    monkeypatch.setattr(AirMenusAPI, "outlet", lambda self: {"id": cfg["outlet"], "name": "X", "brand_name": "X"})
    monkeypatch.setattr(AirMenusAPI, "remaining", lambda self, title, d: None)
    monkeypatch.setattr(am, "now_ist", lambda: datetime(2026, 12, 11, 14, 0, tzinfo=IST))
    req = BookingRequest(url=url, date=d, times=times, party_size=party, guest=GuestInfo("A B", "9876543210"),
                         seating=list(seating), flexible_times=flexible, **kw)
    ev = EventBus(echo=False)
    return AirMenusAdapter(RestaurantInfo(url, booking_url=url), req, ev, Handoff(ev))


NARU = "https://bookings.airmenus.in/eatnaru/order"
KATANA = "https://bookings.airmenus.in/katana/order"


def test_naru_party_of_6_goes_to_a_table_not_the_bar(monkeypatch):
    a = make(NARU, "naru_config.json", 6, [time(20, 30), time(18, 30)], monkeypatch=monkeypatch)
    pf = a.preflight()
    assert pf.ok
    assert pf.is_open is False                       # sold out / closed when captured
    assert pf.suggested_drop == datetime(2026, 12, 14, 20, 0, tzinfo=IST)
    assert not any(o.is_split for o in pf.options)       # a table seats 6: no need to split
    cands = [o.bookings[0] for o in pf.options]
    assert all(c.seating.startswith("TABLE") for c in cands)
    assert all(c.counter_target == 1 for c in cands)     # one table, not 6 clicks
    assert [c.time for c in cands[:3]] == [time(20, 30)] * 3   # time-major order
    assert cands[3].time == time(18, 30)


def test_naru_bar_for_two_with_preference(monkeypatch):
    a = make(NARU, "naru_config.json", 2, [time(20, 30)], seating=["bar"], monkeypatch=monkeypatch)
    pf = a.preflight()
    c = pf.options[0].bookings[0]
    assert c.seating == "RAMEN BAR SEATING" and c.counter_target == 2 and c.guests == 2


def test_naru_party_too_big_without_splitting(monkeypatch):
    pf = make(NARU, "naru_config.json", 9, [time(20, 30)], split="never", monkeypatch=monkeypatch).preflight()
    assert not pf.ok and "party of 9" in pf.warnings[0]


def test_naru_warns_about_nonexistent_time(monkeypatch):
    pf = make(NARU, "naru_config.json", 6, [time(21, 30)], monkeypatch=monkeypatch).preflight()
    assert not pf.ok
    assert any("nearest is 08:30 PM" in w for w in pf.warnings)


def test_katana_party_of_6_uses_community(monkeypatch):
    pf = make(KATANA, "katana_config.json", 6, [time(21, 30)], monkeypatch=monkeypatch).preflight()
    assert pf.ok and pf.is_open is True
    assert [o.label for o in pf.options] == ["09:30 PM @ Community Seating ×6"]
    assert pf.options[0].bookings[0].counter_target == 6


def test_katana_couple_prefers_tightest_fit(monkeypatch):
    pf = make(KATANA, "katana_config.json", 2, [time(21, 30)], monkeypatch=monkeypatch).preflight()
    assert [o.bookings[0].seating for o in pf.options] == ["Table for 2", "Community Seating"]


def test_katana_flexible_fills_in_nearest(monkeypatch):
    pf = make(KATANA, "katana_config.json", 6, [time(21, 0)], flexible=True, monkeypatch=monkeypatch).preflight()
    assert [o.time for o in pf.options][:2] == [time(21, 30), time(19, 0)]


def test_katana_beyond_window_not_open(monkeypatch):
    pf = make(KATANA, "katana_config.json", 4, [time(21, 30)], d=date(2026, 12, 30), monkeypatch=monkeypatch).preflight()
    assert pf.is_open is False


def test_refresh_skips_sold_out(monkeypatch):
    a = make(KATANA, "katana_config.json", 6, [time(19, 0), time(21, 30)], monkeypatch=monkeypatch)
    pf = a.preflight()
    monkeypatch.setattr(AirMenusAPI, "remaining", lambda self, title, d: {time(19, 0): 2, time(21, 30): 8})
    assert [o.time for o in a.refresh_options(pf.options)] == [time(21, 30)]


# ---------------------------------------------------------------- big parties
def sig(opt):
    return [(c.seating, c.guests) for c in opt.bookings]


def test_naru_9_splits_table_plus_bar(monkeypatch):
    pf = make(NARU, "naru_config.json", 9, [time(20, 30)], monkeypatch=monkeypatch).preflight()
    assert pf.ok
    assert all(o.is_split for o in pf.options)
    assert sig(pf.options[0]) == [("TABLE - 1 (Seats 6)", 6), ("RAMEN BAR SEATING", 3)]
    assert pf.options[0].bookings[0].counter_target == 1          # the table counter counts tables
    assert pf.options[0].bookings[1].counter_target == 3
    assert [c.index for c in pf.options[0].bookings] == [0, 1]
    assert any("separate reservations" in w for w in pf.warnings)


def test_naru_12_takes_two_different_tables(monkeypatch):
    pf = make(NARU, "naru_config.json", 12, [time(20, 30)], monkeypatch=monkeypatch).preflight()
    best = sig(pf.options[0])
    assert [n for _, n in best] == [6, 6]
    assert len({t for t, _ in best}) == 2                          # each TABLE-n exists once per slot


def test_katana_10_is_community_plus_table_for_two(monkeypatch):
    pf = make(KATANA, "katana_config.json", 10, [time(19, 0)], monkeypatch=monkeypatch).preflight()
    assert sig(pf.options[0]) == [("Community Seating", 8), ("Table for 2", 2)]
    assert any("Groups larger than 8" in w for w in pf.warnings)  # the restaurant's own note is surfaced


def test_split_is_balanced_and_minimal(monkeypatch):
    # 7 at Katana 1 PM (no community table then) → 4+3 at "Table for 4" first; never 4+2+2 style waste.
    pf = make(KATANA, "katana_config.json", 7, [time(13, 0)], monkeypatch=monkeypatch).preflight()
    assert sig(pf.options[0]) == [("Table for 4", 4), ("Table for 4", 3)]
    assert all(sum(n for _, n in sig(o)) == 7 for o in pf.options)
    # …while 9:30 PM still books the community table in one go
    pf = make(KATANA, "katana_config.json", 7, [time(21, 30), time(13, 0)], monkeypatch=monkeypatch).preflight()
    assert pf.options[0].label == "09:30 PM @ Community Seating ×7" and pf.options[1].is_split


def test_no_split_when_one_booking_fits_unless_allowed(monkeypatch):
    pf = make(NARU, "naru_config.json", 6, [time(20, 30)], monkeypatch=monkeypatch).preflight()
    assert not any(o.is_split for o in pf.options)
    pf = make(NARU, "naru_config.json", 6, [time(20, 30)], split="allow", monkeypatch=monkeypatch).preflight()
    assert [o.is_split for o in pf.options] == [False, False, False, True]
    assert sig(pf.options[3]) == [("RAMEN BAR SEATING", 3), ("RAMEN BAR SEATING", 3)]


def test_forced_party_split(monkeypatch):
    pf = make(KATANA, "katana_config.json", 6, [time(19, 0)], party_split=[4, 2], monkeypatch=monkeypatch).preflight()
    assert sig(pf.options[0]) == [("Table for 4", 4), ("Table for 2", 2)]


def test_party_split_must_add_up(monkeypatch):
    pf = make(KATANA, "katana_config.json", 6, [time(19, 0)], party_split=[4, 1], monkeypatch=monkeypatch).preflight()
    assert not pf.ok


def test_refresh_drops_split_when_seats_gone(monkeypatch):
    a = make(NARU, "naru_config.json", 9, [time(20, 30)], monkeypatch=monkeypatch)
    pf = a.preflight()
    monkeypatch.setattr(AirMenusAPI, "remaining",
                        lambda self, title, d: {time(20, 30): 2 if "BAR" in title else 1})
    assert a.refresh_options(pf.options) == []                     # bar has 2 seats, the party needs 3


def test_replan_remaining_guests(monkeypatch):
    a = make(KATANA, "katana_config.json", 10, [time(19, 0)], monkeypatch=monkeypatch)
    pf = a.preflight()
    held, failed = pf.options[0].bookings                         # community held, table-for-2 failed
    alts = a.replan(time(19, 0), failed.guests, [held], failed)
    assert alts and alts[0].bookings[0].seating != "Table for 2"
    assert alts[0].bookings[0].index == 1                          # still "the 2nd booking" (2nd name)
