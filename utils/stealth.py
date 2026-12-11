"""Browser setup: a real, visible Chrome with a persistent profile, launched through
patchright (an undetected Playwright fork) when available, else Playwright + playwright-stealth.

Why a dedicated persistent profile instead of your everyday Chrome profile?
Chrome locks a profile while it is open, so automation can't share it with your running
browser. A dedicated profile still keeps cookies, logins (e.g. AirMenus OTP login),
autofill and reCAPTCHA reputation between runs - and it builds that reputation over time.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from utils.osdeps import profile_lock

DEFAULT_PROFILE = Path(os.environ.get("RM_PROFILE_DIR", Path.home() / ".reservation-maker" / "chrome-profile"))

# Exception types from both engines, so callers can `except PW_ERRORS:` regardless of engine.
_errors: list[type[BaseException]] = []
try:
    from playwright.sync_api import Error as _PwError, TimeoutError as _PwTimeout
    _errors += [_PwError, _PwTimeout]
except ImportError:  # pragma: no cover
    pass
try:
    from patchright.sync_api import Error as _PrError, TimeoutError as _PrTimeout
    _errors += [_PrError, _PrTimeout]
except ImportError:
    pass
PW_ERRORS: tuple[type[BaseException], ...] = tuple(_errors) or (Exception,)
_timeouts = [e for e in _errors if e.__name__ == "TimeoutError"]
PW_TIMEOUTS: tuple[type[BaseException], ...] = tuple(_timeouts) or (Exception,)


@dataclass
class BrowserSession:
    engine: str
    playwright: Any
    context: Any
    page: Any

    def close(self) -> None:
        for fn in (self.context.close, self.playwright.stop):
            try:
                fn()
            except Exception:
                pass




def launch(
    profile_dir: Optional[Path] = None,
    headless: bool = False,
    engine: str = "auto",
    channel: str = "chrome",
) -> BrowserSession:
    """Launch a persistent Chrome context. engine: auto | patchright | playwright."""
    profile = Path(profile_dir or DEFAULT_PROFILE).expanduser()
    profile.mkdir(parents=True, exist_ok=True)
    lock = profile_lock(profile)
    if lock:
        raise RuntimeError(
            f"Chrome profile {profile} looks in use ({lock.name}). Close the other automated "
            f"Chrome window, or delete {lock} if no Chrome is using it."
        )

    order = ["patchright", "playwright"] if engine == "auto" else [engine]
    last_err: Optional[BaseException] = None
    for name in order:
        try:
            if name == "patchright":
                from patchright.sync_api import sync_playwright
            else:
                from playwright.sync_api import sync_playwright
        except ImportError as e:
            last_err = e
            continue

        pw = sync_playwright().start()
        try:
            kwargs: dict[str, Any] = dict(
                user_data_dir=str(profile),
                channel=channel,
                headless=headless,
                no_viewport=not headless,     # use the real window size when visible
                args=["--start-maximized"] if not headless else [],
            )
            if headless:
                kwargs["viewport"] = {"width": 1366, "height": 900}
            if name == "playwright":
                # patchright already handles these; for stock Playwright remove the obvious tells.
                kwargs["args"] = kwargs["args"] + ["--disable-blink-features=AutomationControlled"]
                kwargs["ignore_default_args"] = ["--enable-automation"]
            try:
                ctx = pw.chromium.launch_persistent_context(**kwargs)
            except PW_ERRORS as e:
                if channel and "chrome" in str(e).lower() and ("not found" in str(e).lower()
                                                             or "executable" in str(e).lower()):
                    kwargs.pop("channel", None)   # Chrome not installed → bundled Chromium
                    ctx = pw.chromium.launch_persistent_context(**kwargs)
                else:
                    raise
            if name == "playwright":
                try:
                    from playwright_stealth import Stealth
                    Stealth().apply_stealth_sync(ctx)
                except ImportError:
                    pass
            ctx.set_default_timeout(10_000)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            return BrowserSession(name, pw, ctx, page)
        except BaseException as e:
            last_err = e
            try:
                pw.stop()
            except Exception:
                pass
            if engine != "auto":
                raise
    raise RuntimeError(f"Could not launch a browser: {last_err}")


def launch_scratch(headless: bool = True) -> BrowserSession:
    """Throwaway, non-persistent browser for read-only work (URL resolution)."""
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    try:
        try:
            browser = pw.chromium.launch(channel="chrome", headless=headless)
        except PW_ERRORS:
            browser = pw.chromium.launch(headless=headless)
        ctx = browser.new_context(locale="en-IN", timezone_id="Asia/Kolkata",
                                  viewport={"width": 1366, "height": 900})
        ctx.set_default_timeout(10_000)
        return BrowserSession("playwright", pw, ctx, ctx.new_page())
    except BaseException:
        pw.stop()
        raise
