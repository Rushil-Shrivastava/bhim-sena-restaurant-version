"""Universal fallback for booking widgets without a dedicated adapter.

Two modes:
  * LLM mode (Claude credentials available): a compact, indexed snapshot of every interactive
    element (all frames, so embedded widgets like SevenRooms/OpenTable iframes work) is given to
    Claude, which drives the page through a small tool set. Every click goes through a local
    policy guard: payment buttons are never pressed, OTP sends and final submits only when the
    request allows it, and a dry run stops before either.
  * Heuristic mode (no credentials): fills what it can recognise (name/phone/email/notes, party
    size selects, date inputs, preferred time buttons) and hands the browser to you.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, ClassVar, Optional

from adapters.base import BookingAdapter
from models import AttemptOutcome, Candidate, Preflight
from utils.otp import INBOX
from utils.debug import capture
from utils.stealth import PW_ERRORS
from utils.timeparse import fmt12, time_aliases

MODEL = os.environ.get("RM_LLM_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("RM_LLM_EFFORT", "medium")
MAX_STEPS = int(os.environ.get("RM_LLM_MAX_STEPS", "40"))

SNAPSHOT_JS = r"""
(args) => {
  const prefix = args.prefix, cap = args.cap;
  document.querySelectorAll('[data-rm-id]').forEach(e => e.removeAttribute('data-rm-id'));
  const sel = 'a[href], button, input:not([type=hidden]), select, textarea, summary, ' +
    '[role=button], [role=link], [role=option], [role=radio], [role=checkbox], [role=tab], ' +
    '[role=gridcell], [role=menuitem], [role=combobox], [role=listbox], [role=spinbutton], ' +
    '[role=switch], [onclick], [tabindex]:not([tabindex="-1"])';
  const nodes = [...document.querySelectorAll(sel)];
  for (const el of document.querySelectorAll('div, span, p, li, td, label')) {
    if (nodes.length > 1500) break;
    const t = (el.innerText || '').trim();
    if (t && t.length <= 40 && getComputedStyle(el).cursor === 'pointer' &&
        !el.querySelector('button, a, input, select, [role=button]')) nodes.push(el);
  }
  const seen = new Set(), out = [], vh = innerHeight;
  for (const el of nodes) {
    if (seen.has(el) || out.length >= cap) continue; seen.add(el);
    const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    const hiddenInput = el.tagName === 'INPUT' && /checkbox|radio/.test(el.type) && el.labels && el.labels.length;
    if ((r.width < 2 || r.height < 2 || cs.visibility === 'hidden' || cs.display === 'none') && !hiddenInput) continue;
    const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
    let name = el.getAttribute('aria-label') || (el.labels && el.labels[0] && el.labels[0].innerText) ||
               el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('alt') || text ||
               (el.querySelector('img[alt],[aria-label]') || {getAttribute: () => ''}).getAttribute('alt') ||
               (el.querySelector('[aria-label]') ? el.querySelector('[aria-label]').getAttribute('aria-label') : '');
    // Calendar tiles etc.: text "19" but a child carries "19 December 2026" → prefer the richer label.
    const childLabel = el.querySelector('[aria-label]') && el.querySelector('[aria-label]').getAttribute('aria-label');
    if (!el.getAttribute('aria-label') && childLabel && text.length <= 4) name = childLabel;
    name = (name || '').replace(/\s+/g, ' ').trim();
    const id = prefix + out.length;
    el.setAttribute('data-rm-id', id);
    const isField = /INPUT|TEXTAREA|SELECT/.test(el.tagName);
    out.push({
      id, tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || '', type: el.type || '',
      name: name.slice(0, 90), text: text && text !== name ? text.slice(0, 60) : '',
      value: isField ? String(el.value || '').slice(0, 50) : '',
      checked: !!el.checked || el.getAttribute('aria-checked') === 'true',
      selected: el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-pressed') === 'true',
      disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
      options: el.tagName === 'SELECT' ? [...el.options].slice(0, 40).map(o => o.text.trim()) : null,
      inView: r.bottom > 0 && r.top < vh,
    });
  }
  return {elements: out, text: (document.body ? document.body.innerText : '').replace(/\n{3,}/g, '\n\n').slice(0, args.textCap)};
}
"""

PAY_RE = re.compile(r"\bpay\b|payment|\bupi\b|card number|razorpay|stripe", re.I)
PROCEED_RE = re.compile(r"proceed|continue|checkout|next", re.I)
OTP_RE = re.compile(r"\b(send|get|request|resend)\b.{0,12}\b(otp|code|verification)\b|\bverify\b", re.I)
FINAL_RE = re.compile(r"^\s*(confirm|complete|submit|book now|reserve now|request (booking|reservation)|"
                      r"place (order|booking)|confirm (booking|reservation)|reserve|book)\s*$", re.I)


@dataclass
class Snapshot:
    url: str
    title: str
    elements: list[dict]
    frames: dict[str, Any]          # element id → frame
    text: str

    def render(self, limit: int = 220) -> str:
        els = sorted(self.elements, key=lambda e: (not e["inView"]))[:limit]
        lines = []
        for e in els:
            kind = e["tag"] + (f"[{e['type']}]" if e["tag"] == "input" and e["type"] else "") + \
                   (f"({e['role']})" if e["role"] else "")
            bits = [f"[{e['id']}] {kind} \"{e['name']}\""]
            if e["text"]:
                bits.append(f"text=\"{e['text']}\"")
            if e["value"]:
                bits.append(f"value=\"{e['value']}\"")
            if e["options"]:
                bits.append("options=" + json.dumps(e["options"], ensure_ascii=False))
            for flag in ("checked", "selected", "disabled"):
                if e[flag]:
                    bits.append(flag)
            if not e["inView"]:
                bits.append("offscreen")
            lines.append(" ".join(bits))
        more = f"\n(+{len(self.elements) - limit} more elements not shown; scroll to see others)" \
            if len(self.elements) > limit else ""
        return (f"URL: {self.url}\nTitle: {self.title}\n\nVisible text (truncated):\n{self.text}\n\n"
                f"Interactive elements:\n" + "\n".join(lines) + more)


def take_snapshot(page, text_cap: int = 3500) -> Snapshot:
    elements, frames, texts = [], {}, []
    for fi, frame in enumerate(page.frames[:8]):
        try:
            res = frame.evaluate(SNAPSHOT_JS, {"prefix": f"f{fi}e" if fi else "e", "cap": 250 if fi == 0 else 150,
                                               "textCap": text_cap if fi == 0 else 1200})
        except PW_ERRORS:
            continue
        for e in res["elements"]:
            frames[e["id"]] = frame
        elements += res["elements"]
        if res["text"].strip():
            texts.append(res["text"] if fi == 0 else f"[iframe {frame.url[:80]}]\n{res['text']}")
    try:
        title = page.title()
    except PW_ERRORS:
        title = ""
    return Snapshot(page.url, title, elements, frames, "\n\n".join(texts))


TOOLS = [
    {"name": "click", "description": "Click an element by its id from the latest snapshot.",
     "strict": True,
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["element_id", "reason", "is_final_submit"],
                      "properties": {"element_id": {"type": "string"},
                                     "reason": {"type": "string", "description": "Why this click, in a few words."},
                                     "is_final_submit": {"type": "boolean", "description":
                                         "True if this click would place/confirm the reservation, send an OTP, or start a payment."}}}},
    {"name": "type_text", "description": "Clear a text field and type into it.", "strict": True,
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["element_id", "text", "press_enter"],
                      "properties": {"element_id": {"type": "string"}, "text": {"type": "string"},
                                     "press_enter": {"type": "boolean"}}}},
    {"name": "select_option", "description": "Choose an option in a <select> element by its visible label.",
     "strict": True,
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["element_id", "option_label"],
                      "properties": {"element_id": {"type": "string"}, "option_label": {"type": "string"}}}},
    {"name": "press_key", "description": "Press a keyboard key on the page (e.g. Escape, Tab, ArrowDown).",
     "strict": True,
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["key"],
                      "properties": {"key": {"type": "string"}}}},
    {"name": "scroll", "description": "Scroll the page to reveal more elements.", "strict": True,
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["direction"],
                      "properties": {"direction": {"type": "string", "enum": ["down", "up"]}}}},
    {"name": "wait", "description": "Wait for the page to update (max 5 seconds).", "strict": True,
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["seconds"],
                      "properties": {"seconds": {"type": "number"}}}},
    {"name": "go_back", "description": "Browser back.", "strict": True,
     "input_schema": {"type": "object", "additionalProperties": False, "properties": {}, "required": []}},
    {"name": "finish", "description": "Stop driving the page and report the outcome.", "strict": True,
     "input_schema": {"type": "object", "additionalProperties": False, "required": ["outcome", "summary"],
                      "properties": {
                          "outcome": {"type": "string", "enum": [
                              "handoff_otp", "handoff_payment", "handoff_login", "handoff_captcha",
                              "ready_to_submit", "confirmed", "no_availability", "failed"]},
                          "summary": {"type": "string", "description": "What was selected/filled and what the human must do next."}}}},
]


class Guard:
    """Local policy check for clicks. The model's own flag is advisory; this is the enforcement."""

    def __init__(self, request):
        self.r = request

    def check(self, label: str, is_final: bool) -> Optional[str]:
        """Return a refusal message, or None if the click may proceed."""
        if PAY_RE.search(label):
            if PROCEED_RE.search(label) and self.r.proceed_to_payment and not self.r.dry_run:
                return None
            return ("BLOCKED: payment controls are for the human. Stop here and call finish with "
                    "outcome handoff_payment.")
        if OTP_RE.search(label):
            if self.r.dry_run:
                return "BLOCKED (dry run): don't send the OTP. Call finish with outcome handoff_otp."
            return None
        if is_final or FINAL_RE.search(label):
            if self.r.dry_run:
                return "BLOCKED (dry run): everything is filled; call finish with outcome ready_to_submit."
            if not self.r.auto_confirm_free:
                return ("BLOCKED: the human confirms final submissions. Make sure every field is filled and "
                        "call finish with outcome ready_to_submit.")
        return None


class GenericDomAdapter(BookingAdapter):
    platform = "generic"
    url_patterns = (re.compile(r".*"),)
    deterministic = False
    #: platform-specific advice appended to the system prompt (subclasses set this)
    hints: ClassVar[str] = ""

    def preflight(self) -> Preflight:
        r = self.request
        pf = Preflight(options=self.default_options()[:1])     # the agent itself walks through the times
        mode = "Claude agent" if self._llm_client() else "heuristic filler (no Claude credentials found)"
        pf.messages.append(f"No dedicated adapter for this site → {mode}.")
        if self.hints:
            pf.messages.append(f"Using {self.platform} hints.")
        if r.party_split:
            pf.messages.append(f"Booking as {len(r.party_split)} separate reservations: "
                               + " + ".join(map(str, r.party_split)) + " guests, each in its own tab.")
        elif r.party_size >= 6:
            pf.warnings.append(f"Many sites cap online bookings (often 4-8 guests). If {r.party_size} isn't offered, "
                               "rerun with e.g. --party-split 4,2 to book several tables.")
        return pf

    # ---------------------------------------------------------------- LLM plumbing
    _client: Any = None
    _client_checked = False

    def _llm_client(self):
        if not GenericDomAdapter._client_checked:
            GenericDomAdapter._client_checked = True
            if os.environ.get("RM_DISABLE_LLM"):
                return None
            try:
                import anthropic
                GenericDomAdapter._client = anthropic.Anthropic()
            except Exception:
                GenericDomAdapter._client = None
        return GenericDomAdapter._client

    _cand: Optional[Candidate] = None

    def _system_prompt(self) -> str:
        r = self.request
        g = r.guest
        cand = self._cand or Candidate(None)
        party = cand.guests or r.party_size
        name = g.name_for(cand.index)
        split_note = (f"\n- This is booking {cand.index + 1} of {len(r.party_split)} for a group of {r.party_size} that the site "
                      f"can't seat in one booking; book exactly {party} here." if r.party_split else "")
        times = ", ".join(fmt12(t) for t in r.times) or "any"
        policy = []
        if r.dry_run:
            policy.append("This is a DRY RUN: fill everything but never send an OTP or submit.")
        policy.append("Never press a button that pays or enters card/UPI details; that's for the human.")
        policy.append("Sending an SMS OTP is allowed (the human will type the code); call finish(handoff_otp) right after.")
        if r.auto_confirm_free:
            policy.append("If the final confirmation requires no payment and no OTP, you may click it (is_final_submit=true).")
        else:
            policy.append("Do not click the final confirm/reserve button; call finish(ready_to_submit) when everything is filled.")
        return f"""You operate a restaurant reservation web page for a user, one tool call at a time.

Goal: reserve a table.
- Date: {r.date:%A %d %B %Y} ({r.date.isoformat()})
- Party size: {party}{split_note}
- Preferred times, best first: {times}{" (other times on the same date are acceptable as a fallback, nearest first)" if r.flexible_times else " (only these)"}
- Seating preference: {", ".join(r.seating) or "none"}
- Guest: name "{name}", phone "{g.phone}" (country code {g.country_code}), email "{g.email or "(none, skip if optional)"}"
- Special requests: "{g.notes or "(none)"}"

How to work:
- After each action you receive a fresh snapshot: page text plus interactive elements as [id] tag "name". Ids change every snapshot; only use ids from the latest one.
- Look for a "Reserve"/"Book a table" entry point if the widget isn't open yet. Dismiss cookie banners/popups.
- Set party size first if the widget asks for it, then date (navigate calendar months as needed), then time.
- Pick the first preferred time that is available. If none are available on that date{", use the nearest other time" if r.flexible_times else ", call finish(no_availability)"}.
- Fill the guest form exactly with the values above. Phone fields often exclude the country code.
- If the site needs a login, captcha, or anything you cannot do, call finish with the matching handoff outcome.
- Be efficient: you have at most {MAX_STEPS} actions.

Policy:
- """ + "\n- ".join(policy) + (f"\n\nSite-specific notes:\n{self.hints}" if self.hints else "")

    def _resolve(self, snap: Snapshot, element_id: str):
        frame = snap.frames.get(element_id)
        if frame is None:
            raise KeyError(element_id)
        meta = next(e for e in snap.elements if e["id"] == element_id)
        return frame.locator(f'[data-rm-id="{element_id}"]').first, meta

    def _run_tool(self, page, snap: Snapshot, name: str, args: dict, guard: Guard) -> tuple[str, Optional[dict]]:
        """Execute one tool call. Returns (result text, finish payload or None)."""
        if name == "finish":
            return "ok", args
        try:
            if name == "click":
                loc, meta = self._resolve(snap, args["element_id"])
                label = f"{meta['name']} {meta['text']}".strip()
                refusal = guard.check(label, bool(args.get("is_final_submit")))
                if refusal:
                    self.events.warn(f"Guard blocked click on “{label[:60]}”")
                    return refusal, None
                self.events.info(f"click “{label[:60]}” ({args.get('reason', '')[:60]})")
                loc.click(timeout=5000)
            elif name == "type_text":
                loc, meta = self._resolve(snap, args["element_id"])
                self.events.info(f"type into “{meta['name'][:40]}”")
                loc.fill(args["text"], timeout=5000)
                if args.get("press_enter"):
                    loc.press("Enter")
            elif name == "select_option":
                loc, meta = self._resolve(snap, args["element_id"])
                self.events.info(f"select “{args['option_label']}” in “{meta['name'][:40]}”")
                loc.select_option(label=args["option_label"], timeout=5000)
            elif name == "press_key":
                page.keyboard.press(args["key"])
            elif name == "scroll":
                page.mouse.wheel(0, 700 if args["direction"] == "down" else -700)
            elif name == "wait":
                page.wait_for_timeout(int(min(max(float(args["seconds"]), 0.2), 5) * 1000))
            elif name == "go_back":
                page.go_back(wait_until="domcontentloaded")
            else:
                return f"Unknown tool {name}", None
        except KeyError:
            return "That element id isn't in the latest snapshot. Use an id from the newest snapshot.", None
        except PW_ERRORS as e:
            return f"Action failed: {str(e).splitlines()[0][:300]}", None
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except PW_ERRORS:
            pass
        page.wait_for_timeout(600)
        return "done", None

    def _run_llm(self, page) -> Optional[dict]:
        import anthropic
        client = self._llm_client()
        guard = Guard(self.request)
        snap = take_snapshot(page)
        messages: list[dict] = [{"role": "user", "content": "Current page:\n\n" + snap.render()}]
        nudged = False
        for step in range(MAX_STEPS):
            if self.abort.is_set():
                return {"outcome": "failed", "summary": "aborted"}
            try:
                resp = client.beta.messages.create(
                    model=MODEL, max_tokens=16000,
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                    output_config={"effort": EFFORT},
                    cache_control={"type": "ephemeral"},
                    system=self._system_prompt(), tools=TOOLS, messages=messages)
            except anthropic.AuthenticationError:
                self.events.warn("Claude credentials rejected; switching to heuristic mode.")
                return None
            except anthropic.RateLimitError:
                self.events.warn("Claude rate-limited; switching to heuristic mode.")
                return None
            except anthropic.APIStatusError as e:
                self.events.error(f"Claude API error {e.status_code}: {e.message}")
                return None
            except anthropic.APIConnectionError:
                self.events.error("Can't reach the Claude API; switching to heuristic mode.")
                return None

            if resp.stop_reason == "refusal":
                return {"outcome": "failed", "summary": "The model declined to continue."}
            messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason == "pause_turn":
                continue
            calls = [b for b in resp.content if b.type == "tool_use"]
            if not calls:
                if nudged:
                    return {"outcome": "failed", "summary": "Agent stopped without reporting an outcome."}
                nudged = True
                messages.append({"role": "user", "content": "Continue with a tool call, or call finish."})
                continue
            results, finish = [], None
            for call in calls:
                if finish is not None:
                    results.append({"type": "tool_result", "tool_use_id": call.id, "content": "skipped"})
                    continue
                text, fin = self._run_tool(page, snap, call.name, dict(call.input), guard)
                finish = fin
                results.append({"type": "tool_result", "tool_use_id": call.id, "content": text,
                                **({"is_error": True} if text.startswith(("BLOCKED", "Action failed", "That element")) else {})})
            if finish is not None:
                messages.append({"role": "user", "content": results})
                return finish
            snap = take_snapshot(page)
            results[-1]["content"] = results[-1]["content"] + "\n\nCurrent page:\n\n" + snap.render()
            messages.append({"role": "user", "content": results})
        return {"outcome": "failed", "summary": f"Ran out of steps ({MAX_STEPS})."}

    # ---------------------------------------------------------------- heuristic mode
    def _run_heuristic(self, page) -> dict:
        r, g = self.request, self.request.guest
        cand = self._cand or Candidate(None)
        party = cand.guests or r.party_size
        name = g.name_for(cand.index)
        filled = []
        parts = name.split()
        fields = [
            (r"first.?name|given name", parts[0] if parts else name, "first name"),
            (r"last.?name|surname|family name", parts[-1] if len(parts) > 1 else "", "last name"),
            (r"full.?name|your name|^\s*name|guest name", name, "name"),
            (r"phone|mobile|contact number|tel", g.phone, "phone"),
            (r"e-?mail", g.email, "email"),
            (r"request|note|occasion|special|comment|dietary|allerg", g.notes, "notes"),
        ]
        for frame in page.frames[:8]:
            for pattern, value, label in fields:
                if not value:
                    continue
                rx = re.compile(pattern, re.I)
                for loc in (frame.get_by_label(rx), frame.get_by_placeholder(rx)):
                    try:
                        if loc.count() and loc.first.is_visible() and not loc.first.input_value(timeout=500):
                            loc.first.fill(value, timeout=2000)
                            filled.append(label)
                            break
                    except PW_ERRORS:
                        continue
            # party size select
            try:
                for i in range(min(frame.locator("select").count(), 8)):
                    sel = frame.locator("select").nth(i)
                    opts = sel.evaluate("s => [...s.options].map(o => o.text)")
                    hint = sel.evaluate("s => (s.labels && s.labels[0] ? s.labels[0].innerText : '') + ' ' + (s.name || '') + ' ' + (s.id || '')")
                    if re.search(r"guest|people|party|person|pax|cover|size", hint + " ".join(opts[:3]), re.I):
                        want = next((o for o in opts if re.fullmatch(rf"\s*{party}\b.*", o)), None)
                        if want:
                            sel.select_option(label=want)
                            filled.append("party size")
                    elif r.times:
                        for t in r.times:
                            want = next((o for o in opts if any(a.lower() in o.lower() for a in time_aliases(t))), None)
                            if want:
                                sel.select_option(label=want)
                                filled.append(f"time {fmt12(t)}")
                                break
            except PW_ERRORS:
                pass
            try:
                di = frame.locator('input[type="date"]')
                if di.count() and di.first.is_visible():
                    di.first.fill(r.date.isoformat())
                    filled.append("date")
            except PW_ERRORS:
                pass
        for t in r.times:   # time buttons/pills
            try:
                for alias in sorted(time_aliases(t), key=len, reverse=True):
                    btn = page.get_by_role("button", name=re.compile(rf"^\s*{re.escape(alias)}\s*$", re.I))
                    if btn.count() and btn.first.is_enabled():
                        btn.first.click()
                        filled.append(f"time {fmt12(t)}")
                        raise StopIteration
            except StopIteration:
                break
            except PW_ERRORS:
                continue
        summary = f"Auto-filled: {', '.join(dict.fromkeys(filled)) or 'nothing recognisable'}."
        return {"outcome": "ready_to_submit", "summary": summary + " Please complete the booking in Chrome."}

    # ---------------------------------------------------------------- OTP
    def _type_otp(self, page) -> None:
        got = INBOX.poll()
        if not got:
            return
        code, src = got
        sel = ('input[autocomplete="one-time-code"], input[name*="otp" i], input[id*="otp" i], '
               'input[aria-label*="otp" i], input[placeholder*="otp" i], input[aria-label*="code" i]')
        for frame in page.frames[:8]:
            boxes = frame.locator(sel)
            try:
                n = boxes.count()
                if not n or not boxes.first.is_visible():
                    continue
                boxes.first.click(timeout=1500)
                if n == 1:
                    boxes.first.fill(code, timeout=1500)
                else:
                    page.keyboard.type(code[:n], delay=60)
                self.events.ok(f"Typed the OTP from {src}; finish the booking in Chrome if it doesn't continue.")
                return
            except PW_ERRORS:
                continue
        self.events.warn(f"Got OTP {code} from {src}, but couldn't find where to type it. Enter it in Chrome.")

    # ---------------------------------------------------------------- attempt
    def attempt(self, page, candidate: Candidate, stop_at_payment: bool = False) -> AttemptOutcome:
        self._cand = candidate
        page.goto(self.url, wait_until="domcontentloaded")      # every attempt starts fresh
        page.wait_for_timeout(1500)
        result = self._run_llm(page) if self._llm_client() else None
        if result is None:
            result = self._run_heuristic(page)
        outcome, summary = result.get("outcome", "failed"), result.get("summary", "")
        self.events.info(f"Agent: {outcome}: {summary}")
        if outcome == "confirmed":
            return AttemptOutcome("confirmed", summary)
        if outcome == "no_availability":
            return AttemptOutcome("sold_out", summary)
        if outcome == "failed":
            capture(page, "agent-failed")
            return AttemptOutcome("retry", summary)
        if self.request.dry_run:
            capture(page, "dry-run-agent")
            return AttemptOutcome("dry_run", summary)
        if stop_at_payment and outcome in ("handoff_payment", "ready_to_submit"):
            return AttemptOutcome("ready", f"{candidate.label}: {summary}")
        prompts = {
            "handoff_otp": "OTP sent: type it here and press Enter (or enter it in Chrome), then finish the booking.",
            "handoff_payment": "Complete the payment in Chrome.",
            "handoff_login": "Log in on the site in Chrome, then finish the booking.",
            "handoff_captcha": "Solve the captcha in Chrome, then finish the booking.",
            "ready_to_submit": "Everything is filled. Review it and submit in Chrome.",
        }
        if outcome == "handoff_otp":
            INBOX.arm()
        kind = "otp" if outcome == "handoff_otp" else outcome
        res = self.handoff.wait(page, kind, f"{prompts.get(outcome, 'Your turn in Chrome.')} ({summary})",
                                on_tick=(lambda: self._type_otp(page)) if outcome == "handoff_otp" else None)
        if res == "aborted":
            return AttemptOutcome("fatal", summary)
        if stop_at_payment:
            return AttemptOutcome("ready", f"{candidate.label}: handed to you in this tab ({summary})")
        return AttemptOutcome("handoff", summary)
