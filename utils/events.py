"""A tiny thread-safe event bus: every log line, status change, countdown and handoff goes
through here so the terminal and the web dashboard show exactly the same thing."""
from __future__ import annotations

import itertools
import logging
import queue
import sys
import threading
import time
from typing import Any

from utils.osdeps import ansi_ok

_LEVEL_COLORS = {"debug": "\033[2m", "info": "", "ok": "\033[32m", "warn": "\033[33m",
                 "error": "\033[31m", "step": "\033[36m", "alert": "\033[1;35m"}
_RESET = "\033[0m"


class EventBus:
    def __init__(self, echo: bool = True, history: int = 2000):
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()
        self._history: list[dict[str, Any]] = []
        self._max = history
        self._ids = itertools.count(1)
        self.echo = echo and sys.stdout.isatty() or echo
        self._color = ansi_ok()
        self._file_log = logging.getLogger("reservation")

    # -- publishing -------------------------------------------------------
    def publish(self, type_: str, **data: Any) -> dict[str, Any]:
        evt = {"id": next(self._ids), "type": type_, "ts": time.time(), **data}
        with self._lock:
            self._history.append(evt)
            if len(self._history) > self._max:
                self._history = self._history[-self._max:]
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(evt)
            except queue.Full:
                pass
        return evt

    def log(self, msg: str, level: str = "info", **data: Any) -> None:
        self.publish("log", level=level, msg=msg, **data)
        self._file_log.log(logging.WARNING if level in ("warn", "error") else logging.INFO, msg)
        if self.echo:
            stamp = time.strftime("%H:%M:%S")
            color = _LEVEL_COLORS.get(level, "") if self._color else ""
            reset = _RESET if color else ""
            tag = {"ok": "✔", "warn": "!", "error": "✖", "step": "→", "alert": "★"}.get(level, "·")
            print(f"{stamp} {color}{tag} {msg}{reset}", flush=True)

    def info(self, msg: str, **d: Any) -> None: self.log(msg, "info", **d)
    def ok(self, msg: str, **d: Any) -> None: self.log(msg, "ok", **d)
    def warn(self, msg: str, **d: Any) -> None: self.log(msg, "warn", **d)
    def error(self, msg: str, **d: Any) -> None: self.log(msg, "error", **d)
    def step(self, msg: str, **d: Any) -> None: self.log(msg, "step", **d)
    def debug(self, msg: str, **d: Any) -> None: self.publish("log", level="debug", msg=msg, **d)

    def status(self, phase: str, detail: str = "", **d: Any) -> None:
        self.publish("status", phase=phase, detail=detail, **d)

    # -- subscribing (web UI) ---------------------------------------------
    def subscribe(self, replay: bool = True) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=5000)
        with self._lock:
            if replay:
                for evt in self._history:
                    q.put_nowait(evt)
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def clear(self) -> None:
        with self._lock:
            self._history.clear()
