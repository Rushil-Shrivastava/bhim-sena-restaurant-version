# Reservation agent: how to use it

You give it a restaurant link (a Google Maps / `share.google` link works), a date, the times you'd like and how
many people. It finds where the restaurant takes bookings and waits for bookings to open if they aren't yet. Then
it clicks through the booking site in a real Chrome window: date, seating, time, guests, OTP, your details,
PROCEED. It stops when the **payment** screen opens and alerts you.

**It never pays for you.** It never enters card or UPI details or presses a pay button.

Built and tested for **Naru Noodle Bar** and **Katana** (both book through AirMenus). Other restaurants work
through a general AI helper that fills what it can and hands over to you ([below](#other-restaurants)).

---

## Contents
1. [One-time setup](#1-one-time-setup)
2. [Put your details in config.yaml](#2-put-your-details-in-configyaml)
3. [Check the plan (no browser)](#3-check-the-plan-no-browser)
4. [Choose how the bot gets your OTP](#4-choose-how-the-bot-gets-your-otp)
5. [Log in once (recommended)](#5-log-in-once-recommended)
6. [Rehearse (safe: sends no OTP, books nothing)](#6-rehearse)
7. [Book for real](#7-book-for-real)
8. [Big groups (more people than one booking allows)](#8-big-groups)
9. [Using the dashboard instead of the terminal](#9-the-dashboard)
10. [Command and option reference](#10-reference)
11. [When something goes wrong](#11-troubleshooting)
12. [What has been tested](#12-what-has-been-tested)

---

## 1. One-time setup

You need a **Mac** with **Google Chrome** installed and **Python 3.11 or newer** (`python3 --version`).
Open Terminal and run:

```bash
cd /Volumes/ExternalSSD/workspace/reservation-maker   # wherever this folder is

# install (uv is fastest; without it: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt)
uv venv .venv && uv pip install -r requirements.txt

# check: should print "usage: main.py [-h] {book,inspect,resolve,login,otp-check,ui} ..."
.venv/bin/python main.py --help
```

Every command below starts with `.venv/bin/python main.py` and is run from this folder.
Only if Chrome isn't installed: `.venv/bin/patchright install chrome`.

**About the Chrome window:** the bot uses its *own* Chrome profile (`~/.reservation-maker/chrome-profile`), not
your everyday one. Your logins there are kept between runs. Chrome can only open a profile once at a time, so
**close the bot's Chrome window before starting another run**. Your normal Chrome can stay open.

---

## 2. Put your details in config.yaml

```bash
cp config.example.yaml config.yaml
open -e config.yaml          # opens it in TextEdit
```

Change at least these lines:

```yaml
google_url: https://share.google/bIoSlE3uVu1tCRjAK   # Naru. Katana is https://share.google/kAhtPucRfhU3sjr9R
date: 2026-12-19              # the day you want to eat. "saturday" or "19 Dec" also work
times: ["20:30", "18:30"]     # best first. "8:30 PM" style works too
party_size: 4

guest_info:
  name: Asha Rao              # your FULL name: Naru and Katana reject initials
  phone: "+91 98765 43210"    # the number the OTP goes to
  email: asha@example.com
  special_requests: ""        # e.g. "Birthday"

drop_time: auto               # auto = wait for the restaurant's announced opening (Naru: Mondays 8 PM)
```

Anything in `config.yaml` can be overridden on the command line (e.g. `--party 6`). Anything missing is asked for
when you run a command. `config.yaml` stays on your machine.

---

## 3. Check the plan (no browser)

```bash
.venv/bin/python main.py inspect
```

This reads the restaurant's live booking data and prints:
- the seating types and which ones fit your group,
- the order the bot will try things in (`Plan: 08:30 PM @ TABLE - 1 (Seats 6) ×6 → …`),
- seats left right now,
- whether your date is open, and if not, when it opens (`Next drop: Mon 14 Dec 2026 08:00 PM IST`).

Read the lines starting with `!`. They warn about things like a time the restaurant doesn't offer
(`9:30 PM isn't a slot here … nearest is 8:30 PM`) or a group that's too big for one booking.

To try other values without editing the file: `.venv/bin/python main.py inspect --party 6 --times "8:30 PM"`.

---

## 4. Choose how the bot gets your OTP

When the site asks to verify your number, the bot presses **SEND OTP**. The code comes to your phone and the bot
types it in. AirMenus sends the code on **WhatsApp** unless the bot switches it to SMS. Pick one way:

**A. You type it (works always, no setup).** When the terminal shows
`>>> OTP sent. Type it here and press Enter`, read the code from WhatsApp, type the 6 digits and press Enter.
A friend holding the phone can read it out to you. You can also type it in the dashboard's OTP box.

**B. Your Mac reads the SMS by itself (iPhone).**
1. iPhone → Settings → Apps → Messages → **Text Message Forwarding** → turn on this Mac.
2. Mac → System Settings → Privacy & Security → **Full Disk Access** → add **Terminal** (or the app you run
   commands in), then quit and reopen it.
3. Add `--otp imessage` to your commands, or put this in `config.yaml`:
   ```yaml
   otp:
     sources: [imessage]
   ```
   The bot then presses "Send OTP on SMS instead" and reads the code from Messages as it arrives.

**C. Your phone forwards the SMS (Android, or an iPhone Shortcut).** Add `--otp webhook`. When a run starts it
prints an address like `http://192.168.1.20:8766/otp?token=AbC123&text=`. Set your SMS-forwarder app (or an iOS
Shortcuts automation "When I get a message → Get contents of URL") to open that address followed by the message
text. Phone and Mac must be on the same Wi-Fi. The address stays the same between runs.

**Test it before the big day:**
```bash
.venv/bin/python main.py otp-check --otp imessage      # or: --otp webhook
```
Send yourself a text like `Your OTP is 482913`. You should see
`✓ Received code 482913 via … Automatic OTP entry will work.` If not, see [troubleshooting](#11-troubleshooting).

Whatever you choose, typing the code (A) always works as a backup.

---

## 5. Log in once (recommended)

AirMenus remembers a verified number. Do the OTP **once now** and on booking night there is no OTP step at all:
one less thing to rush. Nothing gets booked.

```bash
.venv/bin/python main.py login --via https://bookings.airmenus.in/katana/order
```

(`--via` Katana, because login needs a restaurant with open dates; the login then works for Naru too.) Chrome
opens, goes to the number screen and sends the OTP. Give it the code the way you chose in step 4. You'll see
`Logged in. This browser profile now skips the OTP on AirMenus.`

---

## 6. Rehearse

A rehearsal does everything except send the OTP or pay. Use Katana, which has open dates:

```bash
.venv/bin/python main.py book --url https://share.google/kAhtPucRfhU3sjr9R --date saturday --times "9:30 PM" --party 4 --drop now --dry-run
```

Watch the Chrome window. It picks the date, opens the right seating, picks 9:30 PM, sets guests to 4 and fills
your number (or, if you logged in, your checkout details). Then it stops. The terminal ends with
`🧪 dry_run_ok`, and a screenshot is saved in `debug_screenshots/`.

---

## 7. Book for real

### Bookings open now (Katana, most places)

```bash
.venv/bin/python main.py book --drop now
```

### Bookings open at a set time (Naru: every Monday 8 PM)

Start it **any time before**, e.g. 7:30 PM. Keep the Mac plugged in:

```bash
caffeinate -dis .venv/bin/python main.py book --drop auto --watch 20
```

- `--drop auto` waits for the opening time the restaurant announces. Or give it yourself: `--drop "monday 8pm"` /
  `--drop "2026-12-14 20:00"` (IST).
- `caffeinate -dis` stops the Mac from sleeping while it waits.
- `--watch 20` keeps checking for cancellations for 20 minutes if everything sells out.

### What you'll see and what to do

| When | Terminal shows | You do |
|---|---|---|
| Waiting | a countdown; Chrome opens about 90 s before the time | nothing |
| Opening time | `It's open!` (it checks twice a second, so a late opening is caught at once) | nothing |
| Booking | `Trying 08:30 PM @ TABLE - 1 …`, `Guest counter set to …` | don't touch the Chrome window |
| OTP (only if not logged in) | bell + notification + `>>> OTP sent. Type it here and press Enter` | type the code + Enter (or let your Mac/phone do it) |
| Details | `Filled name`, `Ticked the house-rules checkbox`, `Clicked PROCEED` | nothing |
| **Payment** | bell + notification + `Payment screen is open: check date, time and seats, then pay in Chrome.` | **check the details on screen and pay in the Chrome window** |
| Done | `✅ confirmed […]` once the restaurant's confirmation shows | nothing |

If a time sells out while it's trying, it moves on by itself to the next seating/time in the plan (you'll see `!`
lines). If the checkout says the seats are gone, it presses MODIFY BOOKING and tries the next option.

During any "your turn" step, pressing **Enter** without digits means "I'll handle it in Chrome": the bot stops and
leaves the window to you. **Ctrl+C** stops it completely.

Naru and Katana confirm by WhatsApp/email after payment ("confirmed on availability within 48 hours"), as usual.

---

## 8. Big groups

Each booking has a size limit: Naru's bar takes 1–3 people and its tables seat 6; Katana's community table seats
8. If your group doesn't fit one booking, the bot splits it into several bookings **at the same time**:

| Group | What it books |
|---|---|
| Naru, 9 | a table for 6 + 3 bar seats |
| Naru, 12 | two tables of 6 |
| Katana, 10 | community table ×8 + table for 2 |
| Katana, 7 at 1 PM (no community table then) | table for 4 ×4 + table for 4 ×3 |

`inspect` shows the split before you commit.

**How it books them:** each booking gets its own Chrome tab and goes only up to its payment screen. Once **all** of
them are held you get one alert, `All 2 bookings are held … Pay in each Chrome tab`, and you pay in each tab. So
nothing is paid unless the whole group has places. The OTP is needed once; the other tabs reuse the login.

If one part sells out midway, it tries once to seat those people another way at the same time. If that fails, it
tells you exactly what's held (`Only 8 of 10 guests could be held …`). Pay for those tabs to keep them, or close
them to let the seats go.

Options:
- Put other guests' **full names** on the extra bookings (some places allow one booking per person):
  `--extra-names "Vikram Shah"`, or in config.yaml `extra_names: ["Vikram Shah"]` under `guest_info`.
- Choose the sizes yourself: `--party-split 4,2`.
- `--split allow` also splits when single tables are sold out (default: only when one booking can't fit everyone).
  `--split never` turns splitting off.

**Remember:** each part is a separate reservation and payment, and the restaurant may seat you apart. Katana says
"Groups larger than 8? DM or call us for help reserving multiple tables". For big groups, messaging them can be
easier.

---

## 9. The dashboard

If you prefer buttons to the terminal:

```bash
.venv/bin/python main.py ui
```

Open **http://127.0.0.1:8765**. Fill in the form, press **Check plan**, then **Start booking**. The page shows a live
log and the countdown. When the OTP is needed, an **OTP box** appears: type the code and press **Enter OTP**. When
it's your turn in Chrome, press **Resume / I'm done** when finished. Only your own computer can open this page.

---

## 10. Reference

| Command | What it does |
|---|---|
| `book` | Book. It's the default, so `main.py --drop now` works too. |
| `inspect` | Plan, seating, seats left, next opening time. No browser. |
| `login [--via URL]` | One-time OTP login so bookings skip the OTP. Books nothing. |
| `otp-check --otp imessage\|webhook` | Checks that automatic OTP reading works. |
| `resolve LINK` | Shows where a Google link actually books. |
| `ui` | The dashboard at http://127.0.0.1:8765. |

Options for `book` (most also work with `inspect`):

| Option | Meaning |
|---|---|
| `--url`, `--date`, `--times "21:30, 9 PM"`, `--party N` | what to book (overrides config.yaml) |
| `--seating table,bar` | preferred seating, best first (`community`, `bar`, `table`…) |
| `--flexible` | if your times are gone, also take the nearest other times that day |
| `--drop now \| auto \| "monday 8pm" \| "2026-12-14 20:00"` | when to start (IST) |
| `--watch N` | after a sell-out, watch for cancellations for N minutes |
| `--rounds N` | how many passes over the plan (default 5) |
| `--dry-run` | rehearsal: no OTP sent, nothing booked |
| `--no-proceed` | stop at the filled checkout; you press PROCEED |
| `--otp imessage,webhook` · `--otp-channel sms\|whatsapp\|auto` · `--otp-port N` | OTP ([step 4](#4-choose-how-the-bot-gets-your-otp)) |
| `--split auto\|allow\|never` · `--party-split 4,2` · `--max-bookings N` · `--extra-names "A B,C D"` | big groups ([step 8](#8-big-groups)) |
| `--name`, `--phone`, `--email`, `--notes` | your details (override config.yaml) |

The run ends with one line: `✅ confirmed` (booked), `🤝 handed_off` (you finished it in Chrome), `🌓 partial`
(only part of a big group), `🧪 dry_run_ok`, `😞 sold_out`, `⏳ not_open` or `❌ failed`. Everything is also written to
`reservation.log`. Screenshots and page copies from any problem are in `debug_screenshots/`.

---

## 11. Troubleshooting

| Problem | Fix |
|---|---|
| `Chrome profile … looks in use` | Close the bot's Chrome window (not your normal Chrome) and run again. |
| `Config error: Indian mobile numbers are 10 digits…` | Fix `phone` in config.yaml, e.g. `"+91 98765 43210"`. |
| `isn't a slot here … nearest is 8:30 PM` | Use one of the listed times, or add `--flexible`. |
| `not bookable yet` / `not open yet` | Bookings haven't opened. Use `--drop auto` (or the time they open). |
| `otp-check`: `Can't read Messages` | Give Terminal **Full Disk Access** (step 4B) and **reopen Terminal**. |
| `otp-check`: nothing arrives by webhook | Same Wi-Fi? Address copied exactly, including `token=`? If macOS asks whether Python may accept incoming connections, allow it. |
| OTP came on WhatsApp but you set up SMS reading | Just type it in the terminal; that always works. |
| `Site says: Invalid verification code` | Typo or old code: send the right one, or tap **Resend OTP** in Chrome. |
| `BOOK didn't open the slot page` | The site's bot check was slow. It retries by itself; doing `login` and a rehearsal beforehand helps. |
| Something looks wrong in Chrome | At a "your turn" step press **Enter** and finish by hand; otherwise **Ctrl+C**. |

---

## 12. What has been tested

**Live, on the real Naru and Katana sites (11 Dec 2026):** both links resolve; plans use the live seat counts;
rehearsals at Katana for 2, 4, 6 and a **split group of 10** (two tabs) each reached the SEND OTP screen; a
scheduled start fired on time.

**End to end, on a local copy of the AirMenus site** (`tests/e2e/`). It's built from the live pages, the site's own
OTP-screen code and the checkout selectors of the reference bot you shared. These tests run the real program in
real Chrome through every step, including the ones that need a phone and money on the real site:

- single booking: date → seating → time → guests → OTP sent on WhatsApp → switched to SMS → code read from the phone
  forwarder → typed in → checkout filled (name, email, notes, house-rules box) → PROCEED → payment → confirmed
- the **real terminal command**, with the OTP typed into the terminal
- the **dashboard**, with a wrong OTP first (reported), then the right one
- a scheduled start where the restaurant opens 1.5 s late
- a group of 10 in two tabs, with **payment only after both were held** and the second under a different name
- a partial group (`8 of 10 held`), a slot sold out on screen, seats grabbed by someone else at checkout
  (MODIFY BOOKING → next option), Naru's whole-table booking, a rehearsal (no OTP sent, nothing booked), and `login`

Run them yourself with `.venv/bin/python -m pytest` (76 tests, about 75 s). Add `-m "not e2e"` to skip the
browser ones.

**Not yet tested for real, because it needs your phone or a payment:**
- the real OTP arriving on your phone,
- the real checkout page after the OTP,
- the real Razorpay screen.

The local copy follows the reference bot's selectors for those pages, and if a real page looks different the bot
hands over to you instead of guessing. Two things can't be known without paying: whether an unpaid booking at the
payment screen holds its seats while the next tab books, and whether AirMenus allows several bookings from one
number for the same slot.

**To close that gap before Naru:** do step 5 (`login`, books nothing), then one small real booking at Katana.

---

## Other restaurants

`main.py resolve <link>` shows where any Google link books. AirMenus restaurants get everything above. For
anything else (EazyDiner, Zomato/District, OpenTable, a restaurant's own form…) an AI helper drives the page if you
have Claude API access (`ant auth login`, or set `ANTHROPIC_API_KEY`). It fills party size, date, time and your
details. If an OTP is needed it sends it (you give the code as in step 4), and it hands over before any final
submit or payment. Without API access, a simpler filler fills the form fields it recognises and hands over. These
sites have not been tested: use `--dry-run` first, and `--party-split 4,2` if a site caps group size.

## Project layout

```
main.py                 commands (book / inspect / login / otp-check / resolve / ui)
config.py               config.yaml + options → booking request
engine.py               plan → wait for opening → attempts and retries → split groups across tabs → handoff
resolver.py             Google link → booking site
scheduler.py            countdown, Chrome warm-up, clock check
adapters/airmenus.py    Naru/Katana: live data, split planner, the click-through, OTP entry, login
adapters/generic_dom.py AI helper for other sites (never presses pay buttons)
utils/otp.py            OTP inbox, Mac Messages reader, phone webhook
utils/hitl.py           alerts and handing over to you
webui/                  the dashboard
tests/                  76 tests; tests/e2e holds the local AirMenus copy
```
# bhim-sena-restaurant-version
