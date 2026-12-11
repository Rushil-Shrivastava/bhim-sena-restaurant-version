"""A local copy of the AirMenus booking site, for end-to-end tests of the real engine.

The real bookings.airmenus.in can't be driven past SEND OTP without a real phone and a real
payment, so this copy serves every page the bot sees, from inside Chrome (Playwright request
routing, no web server needed):

  /<brand>/order            react-calendar tiles (full-date aria-labels) + seating cards with BOOK
  /<brand>/order/slots      "09:30 PM / 6 LEFT" boxes, guest counter (svg aria-label plus/minus), CONTINUE
  OTP sheet                 #otpMobile + SEND OTP → six "OTP digit N of 6" boxes, WhatsApp first,
                            "Send OTP on SMS instead", auto-verify, role=alert errors (as in the site's JS)
  /<brand>/order/checkout   name / email / tel / notes / hidden #rulesCheck + label, PROCEED
                            (button.Checkout_continue_btn__…, as recorded by the reference bot),
                            booked-out message + MODIFY BOOKING
  api.razorpay.com          payment iframe; "pays" by itself after a delay (stands in for you)

The backend keeps seat counts, OTPs and bookings in Python so tests can assert what was booked.
Planning data comes from the real Naru/Katana configs captured from the live API.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Optional

import engine as engine_mod
from adapters.airmenus import AirMenusAPI
from utils.hitl import Handoff, WaitResult
from utils.stealth import launch as real_launch
from utils.timeparse import now_ist

FIX = Path(__file__).resolve().parent.parent / "fixtures"
SITE = "https://bookings.airmenus.in"


class MockAirMenus:
    def __init__(self, fixture: str = "katana_config.json", brand: str = "katana", *,
                 profile_dir: Path, logged_in: Optional[str] = None,
                 is_open: Callable[[], bool] = lambda: True, webhook: Optional[str] = None,
                 ui_sold_out: set[tuple[str, str]] = frozenset(), booked_out_once: int = 0,
                 seats: Optional[dict[tuple[str, str], int]] = None, auto_pay: bool = False,
                 on_whatsapp: Optional[Callable[[str], None]] = None, headless: bool = True):
        self.cfg = json.loads((FIX / fixture).read_text(encoding="utf-8"))
        self.brand, self.profile_dir, self.headless = brand, Path(profile_dir), headless
        self.url = f"{SITE}/{brand}/order"
        self.logged_in, self.is_open, self.webhook = logged_in, is_open, webhook
        self.ui_sold_out, self.booked_out_left = set(ui_sold_out), booked_out_once
        self.user_pays = auto_pay        # False: "you" pay only once the bot alerts you (see TestHandoff)
        self.user_paid_at: Optional[float] = None
        self.on_whatsapp = on_whatsapp
        self.today = now_ist().date()
        api = AirMenusAPI(brand, "order")
        self.groups: dict[str, list] = {}
        self.left: dict[tuple[str, str, str], int] = {}           # (group, iso date, "HH:MM") → units
        for i in range(14):
            d = self.today + timedelta(days=i)
            gs = api.groups(d, self.cfg)
            self.groups[d.isoformat()] = [
                {"title": g.title, "desc": g.description, "min": g.min_pax, "max": g.max_pax,
                 "table": g.table_mode, "times": [t.strftime("%H:%M") for t in g.times]} for g in gs]
            for g in gs:
                for t in g.times:
                    hm = t.strftime("%H:%M")
                    self.left[(g.title, d.isoformat(), hm)] = (seats or {}).get((g.title, hm), g.slot_pax.get(t, 8))
        self.otp_sends: list[str] = []          # channels, in order
        self.codes: dict[str, str] = {}         # channel → last code
        self.whatsapp_code: Optional[str] = None
        self.bookings: dict[str, dict] = {}
        self.lock = threading.Lock()
        self._saved: list[tuple[object, str, object]] = []

    # ------------------------------------------------------------------ patching the bot
    def apply(self) -> "MockAirMenus":
        mock = self

        def patch(obj, name, value):
            self._saved.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        patch(AirMenusAPI, "config", lambda self_, fresh=False: mock.cfg)
        patch(AirMenusAPI, "outlet", lambda self_: {"id": mock.cfg.get("outlet", 1), "name": mock.brand,
                                                    "brand_name": mock.brand.capitalize()})
        patch(AirMenusAPI, "remaining", lambda self_, title, d: mock.api_remaining(title, d))
        patch(AirMenusAPI, "date_bookable",
              lambda self_, d, cfg=None: (mock.is_open() and d.isoformat() in mock.groups, "mock"))
        patch(Handoff, "notify", lambda self_, title, detail: self_.events.log(f"{title} — {detail}", "alert"))
        orig_wait = Handoff.wait

        def wait(self_, page, kind, *a, **k):          # "you" pay as soon as the bot says so
            if kind == "payment":
                mock.user_pays = True
                mock.user_paid_at = mock.user_paid_at or time.time()
            return orig_wait(self_, page, kind, *a, **k)
        patch(Handoff, "wait", wait)

        def launch(profile_dir=None, headless=False, engine="auto", channel="chrome"):
            s = real_launch(mock.profile_dir, headless=mock.headless, engine=engine)
            mock.install(s.context)
            return s
        patch(engine_mod, "launch", launch)
        return self

    def restore(self) -> None:
        while self._saved:
            obj, name, value = self._saved.pop()
            setattr(obj, name, value)

    def api_remaining(self, title: str, d: date):
        from datetime import time as dtime
        out = {}
        for (g, iso, hm), n in self.left.items():
            if g == title and iso == d.isoformat():
                hh, mm = hm.split(":")
                out[dtime(int(hh), int(mm))] = n
        return out or None

    # ------------------------------------------------------------------ serving the site
    def install(self, context) -> None:
        context.route(f"{SITE}/**", self._site)
        context.route("https://api.razorpay.com/**", self._razorpay)

    def _json(self, route, data, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(data))

    def _site(self, route) -> None:
        u = urllib.parse.urlparse(route.request.url)
        if u.path.startswith("/mock-api/"):
            body = json.loads(route.request.post_data or "{}") if route.request.method == "POST" else {}
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            return self._api(route, u.path[len("/mock-api/"):], body, q)
        boot = {"brand": self.brand, "today": self.today.isoformat(), "loggedIn": self.logged_in,
                "dates": {iso: {"open": self.is_open() and bool(gs), "groups": gs} for iso, gs in self.groups.items()}}
        html = PAGE.replace("__BOOT__", json.dumps(boot))
        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

    def _api(self, route, name: str, body: dict, q: dict) -> None:
        # Compute under the lock, answer outside it: route.fulfill() lets Playwright run other
        # route handlers on this same thread, so holding the lock across it can deadlock.
        with self.lock:
            data, status = self._api_locked(name, body, q)
        self._json(route, data, status)

    def _api_locked(self, name: str, body: dict, q: dict) -> tuple[dict, int]:
        if True:
            if name == "remaining":
                out = {}
                for (g, iso, hm), n in self.left.items():
                    if g == q.get("group") and iso == q.get("date"):
                        out[hm] = 0 if (g, hm) in self.ui_sold_out else n
                return out, 200
            if name == "otp/send":
                ch = body.get("channel", "whatsapp")
                code = f"{secrets.randbelow(900000) + 100000}"
                self.otp_sends.append(ch)
                self.codes = {ch: code}                       # a new send voids the old code
                if ch == "whatsapp":
                    self.whatsapp_code = code
                    if self.on_whatsapp:
                        self.on_whatsapp(code)
                elif self.webhook:                            # your phone forwards the SMS
                    threading.Thread(target=self._forward_sms, args=(code,), daemon=True).start()
                return {"verification_id": secrets.token_hex(4), "channel": ch}, 200
            if name == "otp/verify":
                ok = body.get("code") in self.codes.values()
                return {"ok": ok} if ok else {"error": "Invalid verification code"}, 200 if ok else 400
            if name == "book":
                key = (body["group"], body["date"], body["time"])
                units = int(body["count"])
                if self.booked_out_left > 0:                  # someone else grabbed it seconds earlier
                    self.booked_out_left -= 1
                    self.left[key] = 0
                if self.left.get(key, 0) < units:
                    return {"booked_out": True}, 200
                self.left[key] -= units
                bid = f"B{len(self.bookings) + 1}"
                self.bookings[bid] = {**body, "id": bid, "paid": False, "created_at": time.time()}
                return {"id": bid}, 200
            if name == "pay":
                self.bookings[body["id"]]["paid"] = True
                self.bookings[body["id"]]["paid_at"] = time.time()
                return {"ok": True}, 200
        return {"error": "unknown"}, 404

    def _forward_sms(self, code: str) -> None:
        time.sleep(0.8)
        text = urllib.parse.quote(f"{code} is your OTP for AirMenus reservations. Do not share it.")
        urllib.request.urlopen(f"{self.webhook}{text}", timeout=5).read()

    def _razorpay(self, route) -> None:
        u = urllib.parse.urlparse(route.request.url)
        if u.path == "/can-pay":                                  # has "you" been told to pay yet?
            return self._json(route, {"ok": self.user_pays})
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        route.fulfill(status=200, content_type="text/html", body=f"""<!doctype html><body style="font-family:sans-serif">
<h3>Razorpay (mock)</h3><p>Amount: ₹{q.get('amount', '?')}</p><button id=pay>Pay now</button>
<script>const pay=()=>parent.postMessage({{paid:{json.dumps(q.get('id'))}}},'*');
document.getElementById('pay').onclick=pay;
const t=setInterval(async()=>{{const r=await (await fetch('/can-pay')).json(); if(r.ok){{clearInterval(t); setTimeout(pay,700);}}}},300);
</script></body>""")

    # ------------------------------------------------------------------ assertions helpers
    def paid(self) -> list[dict]:
        return [b for b in self.bookings.values() if b["paid"]]


PAGE = r"""<!doctype html><html><head><meta charset=utf-8><title>AirMenus (mock)</title>
<style>body{font-family:sans-serif;max-width:520px;margin:20px auto}.react-calendar__tile{width:56px;margin:2px}
.sheet{border:1px solid #999;padding:12px;margin-top:12px}.Slots_time_box__hAnID{display:inline-block;border:1px solid #ccc;padding:6px;margin:3px;cursor:pointer}
.sel{background:#cfc}.GroupCards_card{border:1px solid #ddd;margin:6px 0;padding:6px}</style></head><body><div id=app></div>
<script>
const M = __BOOT__;
const base = '/' + M.brand + '/order';
const app = document.getElementById('app');
const MONTHS = ['January','February','March','April','May','June','July','August','September','October','November','December'];
const api = async (p, body) => { const r = await fetch('/mock-api/' + p, body ? {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)} : {}); return {ok: r.ok, data: await r.json()}; };
const fmt12 = hm => { let [h, m] = hm.split(':').map(Number); const ap = h >= 12 ? 'PM' : 'AM'; h = h % 12 || 12; return String(h).padStart(2,'0') + ':' + String(m).padStart(2,'0') + ' ' + ap; };
const sel = () => JSON.parse(sessionStorage.getItem('sel') || '{}');
const setSel = o => sessionStorage.setItem('sel', JSON.stringify({...sel(), ...o}));
if (M.loggedIn && !localStorage.getItem('auth')) localStorage.setItem('auth', JSON.stringify({access:'tok', refresh:'r', phone: M.loggedIn}));
const path = location.pathname.replace(/\/$/, '');
setTimeout(() => { if (path === base) orderPage(); else if (path === base + '/slots') slotsPage(); else if (path === base + '/checkout') checkoutPage(); else app.textContent = 'Not found'; }, 150);

function orderPage() {
  const first = new Date(M.today + 'T00:00:00'); let y = first.getFullYear(), mo = first.getMonth();
  const isos = Object.keys(M.dates).sort(); const last = new Date(isos[isos.length - 1] + 'T00:00:00');
  function render() {
    const days = new Date(y, mo + 1, 0).getDate(); let tiles = '';
    for (let d = 1; d <= days; d++) {
      const iso = y + '-' + String(mo + 1).padStart(2,'0') + '-' + String(d).padStart(2,'0');
      const info = M.dates[iso]; const dis = !(info && info.open);
      tiles += `<button class="react-calendar__tile" data-iso="${iso}" ${dis ? 'disabled' : ''}><abbr aria-label="${d} ${MONTHS[mo]} ${y}">${d}</abbr></button>`;
    }
    const nextOk = new Date(y, mo + 1, 1) <= last;
    app.innerHTML = `<h2>Reservations</h2><div class="react-calendar"><div class="react-calendar__navigation"><span>${MONTHS[mo]} ${y}</span>
      <button class="react-calendar__navigation__next-button" ${nextOk ? '' : 'disabled'}>›</button></div>${tiles}</div><div id=cards></div>`;
    app.querySelector('.react-calendar__navigation__next-button').onclick = () => { mo++; if (mo > 11) { mo = 0; y++; } render(); };
    app.querySelectorAll('.react-calendar__tile:not([disabled])').forEach(b => b.onclick = () => showCards(b.dataset.iso));
  }
  function showCards(iso) {
    const gs = M.dates[iso].groups;
    document.getElementById('cards').innerHTML = gs.map((g, i) => `<div class="GroupCards_card"><div class="GroupCards_header"><p>${g.title}</p><p>${g.desc || ''}</p></div><button class="GroupCards_book" data-i="${i}">BOOK</button></div>`).join('')
      + `<div class="GroupCards_card"><button class="GroupCards_book" data-i="-1">BOOK</button></div>`;
    document.querySelectorAll('.GroupCards_book').forEach(b => b.onclick = () => {
      const g = gs[+b.dataset.i]; if (!g) return;
      setSel({date: iso, group: g.title, table: g.table, min: g.min, max: g.max});
      setTimeout(() => location.href = base + '/slots', 300);           // reCAPTCHA check on the real site
    });
  }
  render();
}

async function slotsPage() {
  const s = sel(); const g = M.dates[s.date].groups.find(x => x.title === s.group);
  const left = (await api('remaining?group=' + encodeURIComponent(s.group) + '&date=' + s.date)).data;
  let chosen = null, count = s.table ? 1 : g.min;
  const maxFor = t => Math.min(s.table ? g.max : g.max, left[t] ?? 0);
  app.innerHTML = `<h3>${g.title}</h3><div id=times>${g.times.map(t => `<div class="Slots_time_box__hAnID" data-t="${t}"><p>${fmt12(t)}</p><p>${left[t] > 0 ? left[t] + ' LEFT' : 'SOLD OUT'}</p></div>`).join('')}</div>
    <h4>Number of Guest(s)</h4><div class="Slots_counter"><button class="Slots_action_btns" id=minus><svg aria-label="minus" data-icon="minus" width=10 height=10></svg></button><span class="Slots_count__2yReW" id=count>${count}</span><button class="Slots_action_btns" id=plus><svg aria-label="plus" data-icon="plus" width=10 height=10></svg></button></div>
    <button class="Slots_continue_btn__3zieR" id=cont disabled>CONTINUE</button><div id=sheet></div>`;
  const upd = () => { document.getElementById('count').textContent = count;
    document.getElementById('cont').disabled = !(chosen && count >= (s.table ? 1 : g.min) && count <= maxFor(chosen));
    document.getElementById('plus').disabled = !!chosen && count >= maxFor(chosen); };
  document.querySelectorAll('.Slots_time_box__hAnID').forEach(b => b.onclick = () => {
    if (!(left[b.dataset.t] > 0)) return; chosen = b.dataset.t;
    document.querySelectorAll('.sel').forEach(x => x.classList.remove('sel')); b.classList.add('sel');
    count = Math.min(count, maxFor(chosen)); upd(); });
  document.getElementById('plus').onclick = () => { if (count < (chosen ? maxFor(chosen) : g.max)) count++; upd(); };
  document.getElementById('minus').onclick = () => { if (count > (s.table ? 1 : g.min)) count--; upd(); };
  document.getElementById('cont').onclick = () => { setSel({time: chosen, count});
    if (localStorage.getItem('auth')) location.href = base + '/checkout'; else otpSheet(); };
  upd();
}

function otpSheet() {
  const sh = document.getElementById('sheet');
  sh.className = 'sheet';
  sh.innerHTML = `<h3>Verify Your Number</h3><p>We'll send a 6-digit OTP to confirm your mobile number for reservation updates.</p>
    <label for=otpMobile>Mobile Number used for Reservations</label><button>Country code: India, +91</button><input id=otpMobile type=tel>
    <button id=send>SEND OTP</button><div role=alert id=err></div>`;
  let phone = '';
  const send = async ch => { const r = await api('otp/send', {phone, channel: ch}); view(r.data.channel); };
  document.getElementById('send').onclick = () => { phone = document.getElementById('otpMobile').value.replace(/\D/g, '');
    if (!/^[6-9]\d{9}$/.test(phone)) { document.getElementById('err').textContent = 'Invalid mobile number'; return; } send('whatsapp'); };
  function view(ch) {
    const other = ch === 'whatsapp' ? 'sms' : 'whatsapp'; const name = {whatsapp: 'WhatsApp', sms: 'SMS'};
    sh.innerHTML = `<p>We have sent a 6-digit OTP to your ${name[ch]} number <span>+91 ${phone}</span></p><div id=boxes>`
      + [1,2,3,4,5,6].map(i => `<input type=tel inputmode=numeric autocomplete="one-time-code" aria-label="OTP digit ${i} of 6">`).join('')
      + `</div><div role=alert id=err></div><button id=sw>Send OTP on ${name[other]} instead</button><button id=ver disabled>VERIFY OTP</button>`;
    const ins = [...sh.querySelectorAll('#boxes input')]; let busy = false;
    const verify = async () => { if (busy) return; busy = true;
      const r = await api('otp/verify', {code: ins.map(x => x.value).join('')}); busy = false;
      if (r.ok) { localStorage.setItem('auth', JSON.stringify({access: 'tok', refresh: 'r', phone})); location.href = base + '/checkout'; }
      else { document.getElementById('err').textContent = r.data.error; ins.forEach(x => x.value = ''); ins[0].focus(); } };
    ins.forEach((el, i) => el.addEventListener('input', e => {
      const d = e.target.value.replace(/\D/g, '');
      if (d.length > 1) [...d].slice(0, 6 - i).forEach((c, k) => ins[i + k].value = c);   // pasted / autofilled code
      else { e.target.value = d; if (d && ins[i + 1]) ins[i + 1].focus(); }
      const all = ins.every(x => x.value); document.getElementById('ver').disabled = !all; if (all) verify(); }));
    document.getElementById('ver').onclick = verify;
    document.getElementById('sw').onclick = () => send(other);
    ins[0].focus();
  }
}

function checkoutPage() {
  const s = sel(); const auth = JSON.parse(localStorage.getItem('auth') || '{}');
  app.innerHTML = `<h3>Checkout</h3><p id=summary>${s.group} · ${s.date} · ${fmt12(s.time)} · ${s.count}</p>
    <input name=name placeholder="Full Name"><input name=email type=email placeholder=Email><input name=mobile type=tel value="${auth.phone || ''}">
    <textarea placeholder="Special requests"></textarea>
    <div class="Checkout_form_check__9rTJQ"><input type=checkbox id=rulesCheck name=readNotes style="display:none"><label for=rulesCheck>I have read the notes and agree to the house rules</label></div>
    <button class="Checkout_continue_btn__96WZe" id=go disabled>PROCEED <span>→</span></button><div id=pay></div>`;
  const $ = q => app.querySelector(q);
  const ok = () => $('#go').disabled = !($('[name=name]').value.trim().length >= 3 && $('#rulesCheck').checked);
  app.addEventListener('input', ok); $('#rulesCheck').addEventListener('change', ok);
  $('#go').onclick = async () => {
    const r = await api('book', {group: s.group, date: s.date, time: s.time, count: s.count, name: $('[name=name]').value,
      email: $('[name=email]').value, phone: $('[name=mobile]').value, notes: $('textarea').value, rules: $('#rulesCheck').checked});
    if (r.data.booked_out) {
      app.innerHTML = `<p>Seats aren't available for the selected slots. Please modify your booking to decrease the number of guests.</p><button class="Checkout_ok_rules__YNORS">MODIFY BOOKING</button>`;
      app.querySelector('button').onclick = () => location.href = base; return; }
    $('#pay').innerHTML = `<iframe class="razorpay-checkout-frame" style="width:100%;height:200px" src="https://api.razorpay.com/mock-pay?id=${r.data.id}&amount=${500 * s.count}"></iframe>`;
  };
  window.addEventListener('message', async e => { if (!e.data || !e.data.paid) return;
    await api('pay', {id: e.data.paid});
    app.innerHTML = `<h2>Booking confirmed</h2><p>Thank you for your booking, ${s.count} at ${fmt12(s.time)}.</p>`; });
}
</script></body></html>"""


class TestHandoff(Handoff):
    """Plays the human: pays when the bot says the payment screen is ready; never presses Enter."""
    __test__ = False

    def __init__(self, events, mock: MockAirMenus, abort=None):
        super().__init__(events, abort)
        self.mock, self.kinds = mock, []

    def wait(self, page, kind, prompt, done_when=None, timeout=None, poll=0.5, on_tick=None) -> WaitResult:
        self.kinds.append(kind)
        return super().wait(page, kind, prompt, done_when, min(timeout or 60, 60), poll, on_tick)


def pick_date(mock: MockAirMenus, group: str, hm: str, min_days: int = 2) -> date:
    for iso, gs in sorted(mock.groups.items()):
        d = date.fromisoformat(iso)
        if (d - mock.today).days >= min_days and any(g["title"] == group and hm in g["times"] for g in gs):
            return d
    raise LookupError(f"no date with {group} at {hm}")
