"""Local dashboard: form → plan → start; live logs over SSE; countdown; one-click Resume after OTP.

Binds to 127.0.0.1 by default. It drives *your* browser with *your* details, so don't expose it.
"""
from __future__ import annotations

import asyncio
import json
import queue
import re
import threading
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

from config import ConfigError, build_request, load_yaml
from engine import BookingEngine, summarize
from models import BookingRequest, GuestInfo
from utils.events import EventBus
from utils.hitl import WebHandoff
from utils.otp import INBOX, extract_code
from utils.timeparse import parse_date, parse_times

STATIC = Path(__file__).resolve().parent / "static"


class Job:
    def __init__(self, events: EventBus):
        self.abort = threading.Event()
        self.handoff = WebHandoff(events, self.abort)
        self.thread: Optional[threading.Thread] = None
        self.result: Optional[dict] = None

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())


def create_app(config_path: Optional[str] = None) -> FastAPI:
    app = FastAPI(title="Reservation agent")
    events = EventBus(echo=True)
    state: dict[str, Any] = {"job": None}
    lock = threading.Lock()

    def file_cfg() -> dict:
        try:
            return load_yaml(config_path)
        except ConfigError:
            return {}

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/defaults")
    def defaults() -> dict:
        cfg = file_cfg()
        cfg.pop("profile_dir", None)
        return cfg

    @app.post("/api/plan")
    async def plan(body: dict) -> dict:
        try:
            req = BookingRequest(
                url=str(body.get("google_url") or "").strip(),
                date=parse_date(str(body.get("date") or "today")),
                times=parse_times(body.get("times") or "20:00"),
                party_size=int(body.get("party_size") or 2),
                guest=GuestInfo(name="-", phone="9999999999"),
                seating=[s.strip().lower() for s in str(body.get("seating") or "").split(",") if s.strip()],
                flexible_times=bool(body.get("flexible_times")),
                split=str(body.get("split") or "auto"),
                party_split=[int(x) for x in str(body.get("party_split") or "").replace("+", ",").split(",") if x.strip()])
            if not req.url:
                raise ValueError("Paste a link first")
        except (ValueError, ConfigError) as e:
            raise HTTPException(400, str(e))
        eng = BookingEngine(req, events, WebHandoff(events))
        pf = await asyncio.to_thread(eng.plan)
        return {"ok": pf.ok, "is_open": pf.is_open, "messages": pf.messages, "warnings": pf.warnings,
                "options": [o.label for o in pf.options], "details": pf.details,
                "suggested_drop": pf.suggested_drop.isoformat() if pf.suggested_drop else None,
                "restaurant": eng.info.to_dict() if eng.info else None,
                "platform": eng.adapter.platform if eng.adapter else None}

    @app.post("/api/book")
    def book(body: dict) -> dict:
        with lock:
            job: Optional[Job] = state["job"]
            if job and job.running:
                raise HTTPException(409, "A booking is already running")
            cfg = {**file_cfg(), **{k: v for k, v in body.items() if v not in (None, "")}}
            cfg["guest_info"] = {**(file_cfg().get("guest_info") or {}), **(body.get("guest_info") or {})}
            try:
                req = build_request(None, cfg, interactive=False)
            except ConfigError as e:
                raise HTTPException(400, str(e))
            job = Job(events)
            state["job"] = job
            eng = BookingEngine(req, events, job.handoff, job.abort, profile_dir=cfg.get("profile_dir"))

            def run() -> None:
                res = eng.run()
                job.result = {"status": res.status.value, "message": res.message, "summary": summarize(res),
                              "slot": res.option.label if res.option else None}
                events.publish("result", **job.result)

            job.thread = threading.Thread(target=run, name="booking", daemon=True)
            job.thread.start()
        return {"started": True, "request": req.describe()}

    @app.post("/api/resume")
    def resume() -> dict:
        job: Optional[Job] = state["job"]
        if not job or not job.running:
            raise HTTPException(409, "Nothing is waiting")
        job.handoff.resume()
        return {"ok": True}

    @app.post("/api/otp")
    def otp(body: dict) -> dict:
        raw = str(body.get("code") or body.get("text") or "")
        compact = re.sub(r"[\s\-.]", "", raw)
        code = compact if re.fullmatch(r"\d{4,8}", compact) else extract_code(raw, length=None)
        if not code:
            raise HTTPException(400, "No 4-8 digit code in that")
        INBOX.put(code, "dashboard")
        return {"ok": True}

    @app.post("/api/stop")
    def stop() -> dict:
        job: Optional[Job] = state["job"]
        if job:
            job.abort.set()
        return {"ok": True}

    @app.get("/api/state")
    def get_state() -> dict:
        job: Optional[Job] = state["job"]
        return {"running": bool(job and job.running), "result": job.result if job else None}

    @app.get("/api/events")
    async def stream() -> StreamingResponse:
        q = events.subscribe(replay=True)

        async def gen():
            try:
                yield "retry: 2000\n\n"
                while True:
                    try:
                        evt = await asyncio.to_thread(q.get, True, 15)
                        yield f"data: {json.dumps(evt, default=str)}\n\n"
                    except queue.Empty:
                        yield ": keep-alive\n\n"
            finally:
                events.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app
