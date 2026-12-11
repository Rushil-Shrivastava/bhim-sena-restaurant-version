"""Zomato / District table booking: a hint profile layered on the generic DOM agent.

Zomato moved dining reservations into its District app/site (district.in); old
zomato.com '/book' links redirect there. Not verified live in this build.
"""
import re

from adapters.generic_dom import GenericDomAdapter


class ZomatoAdapter(GenericDomAdapter):
    platform = "zomato"
    url_patterns = (re.compile(r"https?://(www\.)?(zomato\.com|district\.in)/", re.I),)
    hints = (
        "Zomato/District: open the 'Book a table' section of the restaurant page. Choose the number of guests, "
        "then the date, then a time slot (slots may be split into Lunch/Dinner tabs and may carry pre-booking "
        "offers - choose the plain slot unless only offer slots exist). Login is by phone + OTP: request it and "
        "finish(handoff_otp). Cover-charge bookings lead to payment: finish(handoff_payment). If the site pushes "
        "the app instead of web booking, finish(failed) explaining that."
    )
