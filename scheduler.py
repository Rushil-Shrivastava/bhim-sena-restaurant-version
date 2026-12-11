"""Drop-time scheduling: wait for the exact moment reservations open, with a warm-up hook
(open the browser, load the page, verify login) a little before, and a clock-skew check."""
from __future__ import annotations

import email.utils
import statistics
import threading
import time
from datetime import datetime
from typing import Callable, Optional

import httpx

from utils.events import EventBus
from utils.timeparse import IST, now_ist


def clock_offset(url: str = "https://www.google.com", samples: int = 3) -> Optional[float]:
    """Seconds the local clock is AHEAD of the server's (HTTP Date header, ~1s resolution).

    Positive → our clock runs fast (trusting it would fire early); we subtract it.
    Returns None if it can't be measured.
    """
    offsets = []
    try:
        with httpx.Client(timeout=4, follow_redirects=False) as c:
            for _ in range(samples):
                t0 = time.time()
                r = c.head(url)
                t1 = time.time()
                if "date" not in r.headers:
                    continue
                server = email.utils.parsedate_to_datetime(r.headers["date"]).timestamp()
                # Date header is truncated to the second → add 0.5s on average.
                offsets.append(((t0 + t1) / 2) - (server + 0.5))
    except Exception:
        return None
    return statistics.median(offsets) if offsets else None


def wait_until(
    target: datetime,
    events: EventBus,
    abort: threading.Event,
    warmup: Optional[Callable[[], None]] = None,
    warmup_lead_s: float = 90,
    tick: Optional[Callable[[], None]] = None,
    lead_ms: int = 150,
) -> bool:
    """Sleep until `target` (aware datetime). Returns False if aborted.

    - calls `warmup()` once, `warmup_lead_s` seconds before target
    - calls `tick()` roughly every 0.5s while waiting (used to keep the page alive)
    - fires `lead_ms` early to absorb click/network latency
    """
    target = target.astimezone(IST)
    events.publish("countdown", target=target.isoformat(), active=True)
    events.info(f"Waiting for drop at {target:%a %d %b %Y, %I:%M:%S %p} IST")

    skew = clock_offset()
    if skew is not None and abs(skew) > 1.5:
        events.warn(f"Your clock is off by {skew:+.1f}s vs. internet time - compensating.")
    else:
        skew = 0.0

    warmed = warmup is None
    last_announce = 0.0
    try:
        while True:
            if abort.is_set():
                return False
            now = now_ist().timestamp() - (skew or 0)
            remaining = target.timestamp() - now - lead_ms / 1000
            if not warmed and remaining <= warmup_lead_s:
                warmed = True
                events.step("Warming up the browser before the drop…")
                warmup()  # type: ignore[misc]
                continue
            if remaining <= 0:
                break
            if time.monotonic() - last_announce > (60 if remaining > 300 else 10 if remaining > 30 else 1e9):
                last_announce = time.monotonic()
                mins, secs = divmod(int(remaining), 60)
                hrs, mins = divmod(mins, 60)
                events.info(f"T-minus {hrs:02d}:{mins:02d}:{secs:02d}")
            if remaining > 2:
                if tick:
                    try:
                        tick()
                    except Exception:
                        pass
                time.sleep(min(0.5, remaining - 1.5))
            else:
                time.sleep(0.01)          # fine-grained spin for the last 2 seconds
    finally:
        events.publish("countdown", target=target.isoformat(), active=False)
    events.ok("Drop time reached — go!")
    return True
