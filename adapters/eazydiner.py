"""EazyDiner: a hint profile layered on the generic DOM agent.

Not verified against the live site in this build; it gives the agent platform knowledge
instead of brittle selectors. Promote to a deterministic adapter once you record a run
(`python main.py book ... --dry-run` saves screenshots/HTML to debug_screenshots/).
"""
import re

from adapters.generic_dom import GenericDomAdapter


class EazyDinerAdapter(GenericDomAdapter):
    platform = "eazydiner"
    url_patterns = (re.compile(r"https?://(www\.)?eazydiner\.com/", re.I),)
    hints = (
        "EazyDiner restaurant pages have a 'Book a Table' panel: pick the date strip, then the guest count, "
        "then a time slot (slots are grouped by meal and often show an offer/discount label - the time is what "
        "matters). Booking requires logging in with a mobile number + OTP: fill the number, request the OTP, then "
        "finish(handoff_otp). Deals that need a prepaid voucher are payment flows - stop with handoff_payment."
    )
