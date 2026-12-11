"""Reserve with Google: a hint profile layered on the generic DOM agent.

Used when a Google Maps place offers 'Reserve a table' natively (the booking happens in a
Google panel backed by a partner such as OpenTable, TableCheck, SevenRooms...). Not verified live.
"""
import re

from adapters.generic_dom import GenericDomAdapter


class GoogleReserveAdapter(GenericDomAdapter):
    platform = "google_reserve"
    url_patterns = (re.compile(r"https?://(www\.)?google\.[a-z.]+/(maps/reserve|reserve)", re.I),
                    re.compile(r"https?://reserve\.google\.com/", re.I))
    hints = (
        "This is a Google Maps place or 'Reserve with Google' flow. If the reservation panel isn't open, click "
        "'Reserve a table' (or 'Reserve'/'Book online'). In the panel: party size dropdown, date chips/calendar, "
        "then time chips. If it says the booking continues on a partner site, follow it. Google may require "
        "signing in: finish(handoff_login). The final 'Book'/'Reserve' click is a final submit."
    )
