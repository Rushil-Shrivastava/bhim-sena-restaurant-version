"""Getting the OTP to the bot.

Every source drops codes into one inbox; the adapter types the newest code into the site.

  terminal   type the digits in the terminal (or the dashboard's OTP box) and press Enter. Works for
             WhatsApp *and* SMS, and lets whoever holds the phone read it out to you.
  imessage   macOS only: read SMS forwarded from your iPhone to this Mac (Messages app). Needs
             iPhone → Settings → Messages → Text Message Forwarding → this Mac, and Full Disk Access
             for your terminal app. The adapter switches AirMenus to send the OTP by SMS.
  webhook    a tiny HTTP endpoint on your LAN. Point an Android SMS-forwarder app (or Tasker /
             MacroDroid / an iOS Shortcuts "When I get a message" automation) at it.
             GET/POST http://<this-mac>:8766/otp?token=<token>&text=<message or code>

Only messages that arrive *after* the bot pressed SEND OTP are read, only digits are extracted, and
nothing is stored.
"""
from __future__ import annotations

import json
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from utils.events import EventBus

CODE_RE = re.compile(r"(?<![\d+])(\d{4,8})(?!\d)")
KEYWORD_RE = re.compile(r"otp|one.?time|verification|verify|code|passcode|pin\b|airmenus", re.I)
CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"
APPLE_EPOCH = 978307200
STATE_DIR = Path.home() / ".reservation-maker"


def extract_code(text: str, length: Optional[int] = 6) -> Optional[str]:
    """Pull the most likely OTP out of a message (or a bare '123456')."""
    if not text:
        return None
    text = str(text)
    cands = [(m.group(1), m.start()) for m in CODE_RE.finditer(text)]
    if not cands:
        return None
    if length:
        exact = [c for c in cands if len(c[0]) == length]
        cands = exact or cands
    kws = [m.start() for m in KEYWORD_RE.finditer(text)]
    if kws:
        cands.sort(key=lambda c: min(abs(c[1] - k) for k in kws))
    return cands[0][0]


class OtpInbox:
    """Thread-safe mailbox of codes. `arm()` when an OTP is sent so stale codes are ignored."""

    def __init__(self) -> None:
        self._q: deque[tuple[str, str, float]] = deque()
        self._lock = threading.Lock()
        self.armed_since: Optional[float] = None

    def arm(self) -> None:
        with self._lock:
            self._q.clear()
            self.armed_since = time.time()

    def disarm(self) -> None:
        self.armed_since = None

    def put(self, code: str, source: str) -> None:
        with self._lock:
            self._q.append((code, source, time.time()))

    def poll(self) -> Optional[tuple[str, str]]:
        with self._lock:
            if not self._q:
                return None
            code, source, _ = self._q.pop()      # newest wins
            self._q.clear()
            return code, source


INBOX = OtpInbox()


# ---------------------------------------------------------------- macOS Messages
def check_messages_access() -> tuple[bool, str]:
    if sys.platform != "darwin":
        return False, "Reading SMS from Messages only works on macOS."
    if not CHAT_DB.exists():
        return False, "No Messages database. Open Messages on this Mac and sign in with your Apple ID."
    try:
        con = sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True, timeout=2)
        con.execute("SELECT MAX(ROWID) FROM message").fetchone()
        con.close()
        return True, "Messages database readable."
    except sqlite3.Error as e:
        return False, (f"Can't read Messages ({e}). Give your terminal app Full Disk Access: System Settings → "
                       "Privacy & Security → Full Disk Access → add Terminal/iTerm/VS Code, then restart it.")


def _message_text(text: Optional[str], body: Optional[bytes]) -> str:
    if text:
        return text
    if body:   # newer macOS stores the text in an NSAttributedString typedstream blob
        raw = body.decode("utf-8", errors="ignore")
        i = raw.find("NSString")
        return raw[i + 8:i + 400] if i >= 0 else raw
    return ""


class MessagesWatcher(threading.Thread):
    def __init__(self, inbox: OtpInbox, events: EventBus, interval: float = 0.7):
        super().__init__(daemon=True, name="otp-messages")
        self.inbox, self.events, self.interval = inbox, events, interval
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        try:
            con = sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True, timeout=2, check_same_thread=False)
            last = con.execute("SELECT IFNULL(MAX(ROWID), 0) FROM message").fetchone()[0]
        except sqlite3.Error as e:
            self.events.warn(f"Messages watcher couldn't start: {e}")
            return
        while not self._stop.is_set():
            try:
                rows = con.execute(
                    "SELECT m.ROWID, m.text, m.attributedBody, m.date, IFNULL(h.id, '') FROM message m "
                    "LEFT JOIN handle h ON m.handle_id = h.ROWID WHERE m.ROWID > ? AND m.is_from_me = 0 "
                    "ORDER BY m.ROWID", (last,)).fetchall()
            except sqlite3.Error:
                rows = []
            for rowid, text, body, date, sender in rows:
                last = max(last, rowid)
                since = self.inbox.armed_since
                if since is None:
                    continue
                ts = (date / 1e9 if date and date > 1e12 else (date or 0)) + APPLE_EPOCH
                if ts < since - 10:
                    continue
                msg = _message_text(text, body)
                code = extract_code(msg)
                if code and KEYWORD_RE.search(msg):
                    self.events.ok(f"OTP received via Messages (from {sender[-4:] if sender else '?'}).")
                    self.inbox.put(code, "messages")
            self._stop.wait(self.interval)
        con.close()


# ---------------------------------------------------------------- webhook
def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))      # no packet is sent; picks the LAN interface
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def persistent_token() -> str:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = STATE_DIR / "otp_token"
    if f.exists() and f.read_text(encoding="utf-8").strip():
        return f.read_text(encoding="utf-8").strip()
    tok = secrets.token_urlsafe(9)
    f.write_text(tok, encoding="utf-8")
    f.chmod(0o600)
    return tok


class OtpWebhook:
    def __init__(self, inbox: OtpInbox, events: EventBus, port: int, token: str):
        self.inbox, self.events, self.port, self.token = inbox, events, port, token
        self.server: Optional[ThreadingHTTPServer] = None

    @property
    def url(self) -> str:
        return f"http://{lan_ip()}:{self.port}/otp?token={self.token}&text="

    def start(self) -> bool:
        hook = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:  # keep the terminal clean
                pass

            def _handle(self, body: str = "") -> None:
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if u.path.rstrip("/") != "/otp":
                    self.send_response(404); self.end_headers(); return
                if body:
                    try:
                        data = json.loads(body)
                        if isinstance(data, dict):
                            q.update({k: str(v) for k, v in data.items()})
                    except ValueError:
                        q.update({k: v[0] for k, v in parse_qs(body).items()} or {"text": body})
                if not secrets.compare_digest(q.get("token", ""), hook.token):
                    self.send_response(403); self.end_headers(); self.wfile.write(b"bad token"); return
                code = extract_code(q.get("code") or q.get("text") or q.get("message") or body)
                if code:
                    hook.events.ok("OTP received via phone webhook.")
                    hook.inbox.put(code, "webhook")
                self.send_response(200 if code else 422)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"ok" if code else b"no code found")

            def do_GET(self) -> None:
                self._handle()

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                self._handle(self.rfile.read(n).decode("utf-8", errors="ignore") if n else "")

        try:
            self.server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        except OSError as e:
            self.events.warn(f"OTP webhook couldn't listen on port {self.port}: {e}")
            return False
        threading.Thread(target=self.server.serve_forever, daemon=True, name="otp-webhook").start()
        return True

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()


# ---------------------------------------------------------------- lifecycle
class OtpSources:
    """Start/stop the configured sources for one run."""

    def __init__(self, request, events: EventBus):
        self.req, self.events = request, events
        self.watcher: Optional[MessagesWatcher] = None
        self.webhook: Optional[OtpWebhook] = None

    @property
    def wants_sms(self) -> bool:
        ch = (self.req.otp_channel or "auto").lower()
        return ch == "sms" or (ch == "auto" and "imessage" in self.req.otp_sources)

    def start(self) -> None:
        srcs = [s.lower() for s in self.req.otp_sources]
        if "imessage" in srcs:
            ok, msg = check_messages_access()
            if ok:
                self.watcher = MessagesWatcher(INBOX, self.events)
                self.watcher.start()
                self.events.ok("OTP: watching Messages for forwarded SMS.")
            else:
                self.events.warn(f"OTP: {msg} Falling back to typing the code.")
        if "webhook" in srcs:
            token = self.req.otp_webhook_token or persistent_token()
            self.webhook = OtpWebhook(INBOX, self.events, self.req.otp_webhook_port, token)
            if self.webhook.start():
                self.events.ok(f"OTP webhook listening: {self.webhook.url}<message text>")
        self.events.info("OTP: you can also type the code here (or in the dashboard) and press Enter.")

    def stop(self) -> None:
        for s in (self.watcher, self.webhook):
            if s:
                s.stop()
