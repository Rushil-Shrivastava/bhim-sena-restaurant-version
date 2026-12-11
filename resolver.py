"""Resolve a Google Share / Maps link (or any restaurant URL) to the page where the table is booked.

Strategy, cheapest first:
 1. Already a known booking platform?                       → done
 2. Follow HTTP redirects (share.google often redirects straight to the booking page:
    both Naru and Katana links land on bookings.airmenus.in).
 3. Scan the landing HTML for booking-platform URLs (Google Maps embeds its
    'Reserve a table' / website links in page data).
 4. Render the page in a headless browser: Maps place panel / Search knowledge panel →
    'Reserve a table', 'Book', 'Website' links; name & address.
 5. Open the official website and look for booking widgets (iframes) or Book/Reserve CTAs.
"""
from __future__ import annotations

import html as htmllib
import re
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from models import RestaurantInfo
from utils.events import EventBus

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

PLATFORMS: list[tuple[str, re.Pattern]] = [
    ("airmenus", re.compile(r"^https?://bookings\.airmenus\.in/[^/?#]+/[^/?#]+", re.I)),
    ("eazydiner", re.compile(r"^https?://(www\.)?eazydiner\.com/[^?#]*", re.I)),
    ("zomato", re.compile(r"^https?://(www\.)?zomato\.com/[^?#]*(book|table)", re.I)),
    ("zomato", re.compile(r"^https?://(www\.)?district\.in/[^?#]*", re.I)),
    ("dineout", re.compile(r"^https?://(www\.)?(dineout\.co\.in|swiggy\.com/dineout)", re.I)),
    ("google_reserve", re.compile(r"^https?://(www\.)?google\.[a-z.]+/maps/reserve|^https?://reserve\.google\.com", re.I)),
    ("sevenrooms", re.compile(r"^https?://(www\.)?sevenrooms\.com/(reservations|explore)", re.I)),
    ("opentable", re.compile(r"^https?://(www\.)?opentable\.[a-z.]+/(r/|restref|restaurant|booking)", re.I)),
    ("resy", re.compile(r"^https?://(www\.)?resy\.com/cities/", re.I)),
    ("tock", re.compile(r"^https?://(www\.)?exploretock\.com/", re.I)),
    ("tablecheck", re.compile(r"^https?://(www\.)?tablecheck\.com/", re.I)),
    ("thefork", re.compile(r"^https?://(www\.)?thefork\.[a-z.]+/restaurant", re.I)),
    ("quandoo", re.compile(r"^https?://(www\.)?quandoo\.[a-z.]+/", re.I)),
    ("chope", re.compile(r"^https?://(www\.)?chope\.co/", re.I)),
]
CTA_RE = re.compile(r"reserv|book (a )?table|book now|table booking|make a booking|book online|bookings?$", re.I)
GOOGLE_HOST_RE = re.compile(r"(^|\.)google\.[a-z.]+$|(^|\.)goo\.gl$|^share\.google$|^g\.co$", re.I)
URL_IN_TEXT = re.compile(r"https?://[^\s\"'<>\\)]+")


def detect_platform(url: str) -> Optional[str]:
    for name, rx in PLATFORMS:
        if rx.search(url or ""):
            return name
    return None


def unwrap_google(url: str) -> str:
    """google.com/url?q=<target> → target."""
    p = urlparse(url)
    if GOOGLE_HOST_RE.search(p.netloc or "") and p.path in ("/url", "/aclk"):
        q = parse_qs(p.query)
        for key in ("q", "url", "adurl"):
            if q.get(key):
                return q[key][0]
    return url


def _urls_in(text: str) -> list[str]:
    text = text.replace("\\u003d", "=").replace("\\u0026", "&").replace("\\/", "/")
    text = htmllib.unescape(text)
    return [unwrap_google(unquote(u) if "%3A%2F%2F" in u else u).rstrip(".,;") for u in URL_IN_TEXT.findall(text)]


def _first_platform(urls: list[str]) -> Optional[tuple[str, str]]:
    for u in urls:
        name = detect_platform(u)
        if name:
            return name, u
    return None


def resolve(url: str, events: Optional[EventBus] = None, use_browser: bool = True) -> RestaurantInfo:
    ev = events or EventBus(echo=False)
    info = RestaurantInfo(input_url=url)
    url = url.strip()

    hit = _first_platform([url])
    if hit:
        info.platform, info.booking_url = hit
        ev.ok(f"Direct {hit[0]} booking link.")
        return info

    # 2-3. Redirect chain + HTML scan
    final_url, html = url, ""
    try:
        with httpx.Client(follow_redirects=True, timeout=12, headers={
                "User-Agent": UA, "Accept-Language": "en-IN,en;q=0.9"}) as c:
            r = c.get(url)
            info.redirect_chain = [str(h.url) for h in r.history] + [str(r.url)]
            final_url = unwrap_google(str(r.url))
            html = r.text if "html" in r.headers.get("content-type", "") else ""
    except httpx.HTTPError as e:
        info.notes.append(f"HTTP resolution failed: {e}")

    hit = _first_platform(info.redirect_chain + [final_url])
    if hit:
        info.platform, info.booking_url = hit
        ev.ok(f"Link redirects straight to {hit[0]}: {hit[1]}")
        return info

    if html:
        m = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', html) or \
            re.search(r"<title>([^<]+)</title>", html)
        if m:
            info.name = htmllib.unescape(m.group(1)).split(" · ")[0].split(" - Google")[0].strip()
        hit = _first_platform(_urls_in(html))
        if hit:
            info.platform, info.booking_url = hit
            ev.ok(f"Found a {hit[0]} booking link in the page data.")
            return info

    if not use_browser:
        info.notes.append("No booking link found without a browser.")
        return info

    # 4-5. Browser
    from utils.stealth import PW_ERRORS, launch_scratch
    ev.step("Opening the place page in a headless browser to look for booking links…")
    sess = launch_scratch(headless=True)
    try:
        page = sess.page
        page.goto(final_url, wait_until="domcontentloaded", timeout=20000)
        if "consent." in page.url:
            for label in ("Accept all", "I agree", "Reject all"):
                try:
                    page.get_by_role("button", name=label).first.click(timeout=2000)
                    break
                except PW_ERRORS:
                    continue
        page.wait_for_timeout(3500)
        _extract_google_place(page, info)
        if not info.booking_url:
            links = _collect_links(page)
            hit = _first_platform(links)
            if hit:
                info.platform, info.booking_url = hit
        if not info.booking_url and info.website:
            ev.step(f"No booking link on Google; checking the website {info.website}")
            _scan_website(page, info, ev)
        if not info.booking_url and GOOGLE_HOST_RE.search(urlparse(page.url).netloc or ""):
            # Google shows a native 'Reserve a table' panel without a link → let the agent click it.
            try:
                if page.get_by_role("button", name=re.compile(r"reserve a table", re.I)).count():
                    info.platform, info.booking_url = "google_reserve", page.url
            except PW_ERRORS:
                pass
        if not info.booking_url:
            info.booking_url = info.website or page.url
            info.platform = "custom"
            info.notes.append("No known booking platform found; the AI/DOM agent will start from this page.")
    except PW_ERRORS as e:
        info.notes.append(f"Browser resolution failed: {str(e).splitlines()[0]}")
        info.booking_url = info.booking_url or final_url
        info.platform = info.platform or "custom"
    finally:
        sess.close()
    if info.booking_url:
        ev.ok(f"Booking page: {info.booking_url} ({info.platform})")
    return info


def _collect_links(page) -> list[str]:
    from utils.stealth import PW_ERRORS
    urls: list[str] = []
    for frame in page.frames[:10]:
        try:
            urls += [frame.url]
            urls += frame.evaluate("""() => [
                ...[...document.querySelectorAll('a[href]')].map(a => a.href),
                ...[...document.querySelectorAll('iframe[src]')].map(f => f.src),
                ...[...document.querySelectorAll('[data-href],[data-url]')].map(e => e.dataset.href || e.dataset.url)]""")
        except PW_ERRORS:
            continue
    return [unwrap_google(u) for u in urls if u]


def _extract_google_place(page, info: RestaurantInfo) -> None:
    from utils.stealth import PW_ERRORS
    try:
        data = page.evaluate("""() => {
            const q = s => document.querySelector(s);
            const h1 = q('h1');
            const addr = q('button[data-item-id="address"]') || q('[data-attrid*="address"]');
            const site = q('a[data-item-id="authority"]') ||
                         [...document.querySelectorAll('a')].find(a => /^website$/i.test((a.innerText || a.getAttribute('aria-label') || '').trim()));
            const reserve = [...document.querySelectorAll('a[href]')].filter(a =>
                /reserv|book/i.test((a.innerText || '') + ' ' + (a.getAttribute('aria-label') || '')));
            return {name: h1 ? h1.innerText.trim() : null,
                    address: addr ? (addr.getAttribute('aria-label') || addr.innerText).replace(/^Address:\\s*/i, '').trim() : null,
                    website: site ? site.href : null,
                    reserve: reserve.map(a => a.href)};
        }""")
    except PW_ERRORS:
        return
    info.name = data.get("name") or info.name
    info.address = data.get("address") or info.address
    if data.get("website"):
        info.website = unwrap_google(data["website"])
    for href in data.get("reserve") or []:
        href = unwrap_google(href)
        p = detect_platform(href)
        if p:
            info.platform, info.booking_url = p, href
            return
    # A reserve link to a non-platform site (restaurant's own booking page) still beats nothing.
    for href in data.get("reserve") or []:
        href = unwrap_google(href)
        if href.startswith("http") and not GOOGLE_HOST_RE.search(urlparse(href).netloc or ""):
            info.platform, info.booking_url = "custom", href
            return


def _scan_website(page, info: RestaurantInfo, ev: EventBus, depth: int = 1) -> None:
    from utils.stealth import PW_ERRORS
    try:
        page.goto(info.website, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(2500)
    except PW_ERRORS as e:
        info.notes.append(f"Website didn't load: {str(e).splitlines()[0]}")
        return
    hit = _first_platform(_collect_links(page))
    if hit:
        info.platform, info.booking_url = hit
        ev.ok(f"Website uses {hit[0]}.")
        return
    try:
        ctas = page.evaluate("""() => [...document.querySelectorAll('a, button, [role=button]')]
            .map(e => ({text: (e.innerText || e.getAttribute('aria-label') || '').trim().slice(0, 60),
                        href: e.href || e.getAttribute('data-href') || ''}))
            .filter(x => x.text)""")
    except PW_ERRORS:
        ctas = []
    for c in ctas:
        if CTA_RE.search(c["text"]):
            if c["href"] and c["href"].startswith("http"):
                target = unwrap_google(c["href"])
                p = detect_platform(target)
                if p:
                    info.platform, info.booking_url = p, target
                    return
                if depth > 0 and urlparse(target).netloc == urlparse(info.website).netloc:
                    sub = RestaurantInfo(input_url=target, website=target)
                    _scan_website(page, sub, ev, depth - 1)
                    if sub.booking_url and sub.platform != "custom":
                        info.platform, info.booking_url = sub.platform, sub.booking_url
                        return
                info.platform, info.booking_url = "custom", target
                ev.info(f"Website has a '{c['text']}' link → {target}")
                return
            info.platform, info.booking_url = "custom", page.url
            ev.info(f"Website has a '{c['text']}' button (JS widget); the agent will open it.")
            return
