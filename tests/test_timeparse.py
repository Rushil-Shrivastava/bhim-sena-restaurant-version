from datetime import date, datetime, time

import pytest

from utils.timeparse import (IST, date_label_regex, find_times, infer_weekly_drop, order_by_preference,
                             parse_date, parse_drop, parse_time, parse_times)


@pytest.mark.parametrize("s,expected", [
    ("21:30", time(21, 30)), ("9:30 PM", time(21, 30)), ("09:30PM", time(21, 30)), ("9.30 pm", time(21, 30)),
    ("9 pm", time(21, 0)), ("12:30 PM", time(12, 30)), ("12:00 AM", time(0, 0)), ("2130", time(21, 30)),
    ("8:30 p.m.", time(20, 30)),
])
def test_parse_time(s, expected):
    assert parse_time(s) == expected


def test_parse_time_rejects_ambiguous():
    with pytest.raises(ValueError):
        parse_time("9")


def test_parse_times_dedupes_and_keeps_order():
    assert parse_times("21:30, 9:30 PM, 20:30") == [time(21, 30), time(20, 30)]


def test_find_times_on_slot_box():
    assert find_times("09:30 PM\n8 LEFT") == [time(21, 30)]


TODAY = date(2026, 12, 11)  # a Friday


@pytest.mark.parametrize("s,expected", [
    ("2026-12-19", date(2026, 12, 19)), ("19/12/2026", date(2026, 12, 19)), ("19 Dec", date(2026, 12, 19)),
    ("December 19", date(2026, 12, 19)), ("19th December 2026", date(2026, 12, 19)),
    ("saturday", date(2026, 12, 12)), ("tomorrow", date(2026, 12, 12)), ("5 Jan", date(2027, 1, 5)),
])
def test_parse_date(s, expected):
    assert parse_date(s, TODAY) == expected


@pytest.mark.parametrize("label", [
    "19 December 2026", "December 19, 2026", "Saturday, December 19, 2026", "19 Dec 2026",
])
def test_calendar_labels_all_locales(label):
    assert date_label_regex(date(2026, 12, 19)).search(label)


@pytest.mark.parametrize("label", ["9 December 2026", "December 1, 2026", "19 December 2027", "29 December 2026"])
def test_calendar_labels_no_false_positives(label):
    assert not date_label_regex(date(2026, 12, 19)).search(label)


def test_infer_weekly_drop_from_naru_notice():
    now = datetime(2026, 12, 11, 14, 0, tzinfo=IST)
    text = "SOLD OUT : Next opens on 14th December. Reservations open every Monday at 8 PM. Please check our Instagram"
    assert infer_weekly_drop(text, now) == datetime(2026, 12, 14, 20, 0, tzinfo=IST)


def test_drop_still_today_within_grace():
    now = datetime(2026, 12, 14, 20, 3, tzinfo=IST)
    assert parse_drop("monday 8pm", now) == datetime(2026, 12, 14, 20, 0, tzinfo=IST)


def test_parse_drop_iso():
    assert parse_drop("2026-12-14 20:00") == datetime(2026, 12, 14, 20, 0, tzinfo=IST)


def test_order_by_preference_flexible():
    avail = [time(12, 30), time(18, 30), time(20, 30)]
    assert order_by_preference(avail, [time(21, 0), time(20, 30)], False) == [time(20, 30)]
    assert order_by_preference(avail, [time(21, 0)], True) == [time(20, 30), time(18, 30), time(12, 30)]
