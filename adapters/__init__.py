"""Adapter registry: deterministic adapters first, the AI/DOM agent as the catch-all."""
from __future__ import annotations

from typing import Type

from adapters.base import BookingAdapter
from adapters.airmenus import AirMenusAdapter
from adapters.eazydiner import EazyDinerAdapter
from adapters.generic_dom import GenericDomAdapter
from adapters.google_reserve import GoogleReserveAdapter
from adapters.zomato import ZomatoAdapter

# Order matters: first match wins. GenericDomAdapter matches everything.
REGISTRY: list[Type[BookingAdapter]] = [
    AirMenusAdapter,
    EazyDinerAdapter,
    ZomatoAdapter,
    GoogleReserveAdapter,
    GenericDomAdapter,
]


def pick_adapter(url: str, force: str | None = None) -> Type[BookingAdapter]:
    if force:
        for cls in REGISTRY:
            if cls.platform == force:
                return cls
        raise ValueError(f"Unknown adapter {force!r}. Options: {[c.platform for c in REGISTRY]}")
    for cls in REGISTRY:
        if cls.matches(url):
            return cls
    return GenericDomAdapter
