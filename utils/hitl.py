"""Human-in-the-loop handoff.

The bot drives everything it can, then hands the browser to you for the parts only you
should do (OTP, payment). While it waits it keeps watching the page: if it sees the step
complete (e.g. the OTP modal disappears and the checkout form shows up) it carries on by
itself. Pressing Enter (CLI) or "Resume" (web UI) tells it you are done / taking over.
"""
from __future__ import annotations

import queue
import re
import sys
import threading
import time
from typing import Callable, Literal, Optional

from utils.events import EventBus
from utils.osdeps import desktop_alert
from utils.otp import INBOX
from utils.stealth import PW_ERRORS

WaitResult = Literal["user", "condition", "timeout", "aborted"]


class Handoff:
    def __init__(self, events: EventBus, abort: Optional[threading.Event] = None):
        self.events = events
        self.abort = abort or threading.Event()

    # Subclasses implement these two.
    def _drain(self) -> None: ...
    def _user_signalled(self) -> bool: return False

    def notify(self, title: str, detail: str) -> None:
        """Terminal bell + macOS notification + web UI alert."""
        print("\a", end="", flush=True)
        self.events.log(f"{title} — {detail}", "alert")
        desktop_alert(title, detail)

    def wait(
        self,
        page,
        kind: str,
        prompt: str,
        done_when: Optional[Callable[[], bool]] = None,
        timeout: Optional[float] = None,
        poll: float = 0.5,
        on_tick: Optional[Callable[[], None]] = None,
    ) -> WaitResult:
        """Block until the user signals, `done_when()` becomes true, timeout, or abort.

        Polls with page.wait_for_timeout so Playwright keeps processing events meanwhile.
        `on_tick` runs every poll (e.g. to type an OTP that just arrived).
        """
        self._drain()
        self.events.publish("handoff", kind=kind, prompt=prompt, active=True)
        self.notify("Your turn" if kind != "info" else "Heads up", prompt)
        deadline = time.monotonic() + timeout if timeout else None
        result: WaitResult = "timeout"
        try:
            while True:
                if self.abort.is_set():
                    result = "aborted"; break
                if self._user_signalled():
                    result = "user"; break
                if on_tick is not None:
                    try:
                        on_tick()
                    except PW_ERRORS:
                        pass
                if done_when is not None:
                    try:
                        if done_when():
                            result = "condition"; break
                    except PW_ERRORS:
                        pass
                    except Exception:
                        pass
                if deadline and time.monotonic() > deadline:
                    result = "timeout"; break
                try:
                    page.wait_for_timeout(int(poll * 1000))
                except PW_ERRORS:
                    # Page/browser closed by the user: treat as "user is done".
                    result = "user"; break
        finally:
            self.events.publish("handoff", kind=kind, prompt="", active=False, result=result)
        return result


class CliHandoff(Handoff):
    """Reads Enter presses from a single background stdin reader thread."""

    _lines: "queue.Queue[str]" = queue.Queue()
    _reader_started = False
    _lock = threading.Lock()

    def __init__(self, events: EventBus, abort: Optional[threading.Event] = None):
        super().__init__(events, abort)
        with CliHandoff._lock:
            if not CliHandoff._reader_started and sys.stdin and not sys.stdin.closed:
                threading.Thread(target=self._reader, daemon=True).start()
                CliHandoff._reader_started = True

    @classmethod
    def _reader(cls) -> None:
        try:
            for line in sys.stdin:
                cls._handle_line(line)
        except (OSError, ValueError):       # stdin closed / not readable (e.g. under a test runner)
            return

    @classmethod
    def _handle_line(cls, line: str) -> None:
        code = line.strip().replace(" ", "")
        if re.fullmatch(r"\d{4,8}", code):         # a typed OTP, not an "I'm done"
            INBOX.put(code, "terminal")
            return
        cls._lines.put(line)

    def _drain(self) -> None:
        while not self._lines.empty():
            self._lines.get_nowait()

    def _user_signalled(self) -> bool:
        try:
            self._lines.get_nowait()
            return True
        except queue.Empty:
            return False

    def wait(self, page, kind, prompt, done_when=None, timeout=None, poll=0.5, on_tick=None) -> WaitResult:
        tail = ("type the code and press Enter; a bare Enter means you'll handle it in Chrome" if kind == "otp"
                else "press Enter here when you are done")
        print(f"\n>>> {prompt}\n>>> ({tail})\n", flush=True)
        return super().wait(page, kind, prompt, done_when, timeout, poll, on_tick)


class WebHandoff(Handoff):
    """Resumed by POST /api/resume from the dashboard."""

    def __init__(self, events: EventBus, abort: Optional[threading.Event] = None):
        super().__init__(events, abort)
        self._resume = threading.Event()

    def resume(self) -> None:
        self._resume.set()

    def _drain(self) -> None:
        self._resume.clear()

    def _user_signalled(self) -> bool:
        if self._resume.is_set():
            self._resume.clear()
            return True
        return False
