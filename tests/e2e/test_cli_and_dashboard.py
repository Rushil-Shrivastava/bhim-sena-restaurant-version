"""The two ways a person drives it: the terminal (typing the OTP) and the dashboard (OTP box)."""
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.e2e.mock_site import MockAirMenus, pick_date

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("mode", [
    "pipe",                                                    # works on every OS (Windows included)
    pytest.param("tty", marks=pytest.mark.skipif(sys.platform == "win32", reason="pty is Unix-only")),
])
def test_cli_book_typing_the_otp_in_the_terminal(tmp_path, mode):
    """The real `main.py book` command; the test reads the OTP off the "phone" and types it in."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n", encoding="utf-8")
    cmd = [sys.executable, "-m", "tests.e2e.cli_runner", str(tmp_path / "profile"), str(cfg)]
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    if mode == "tty":
        import pty
        fd, tty = pty.openpty()
        proc = subprocess.Popen(cmd, cwd=ROOT, stdin=tty, stdout=tty, stderr=tty, env=env, start_new_session=True)
        os.close(tty)
        write = lambda b: os.write(fd, b)
        read_one = lambda: os.read(fd, 4096)
    else:
        # A console that can't print ✔/emoji, like a Windows cp1252 console or redirect.
        env["PYTHONIOENCODING"] = "cp1252"
        proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env)
        def write(b):
            proc.stdin.write(b)
            proc.stdin.flush()
        read_one = lambda: proc.stdout.read1(4096)

    chunks: "queue.Queue[bytes]" = queue.Queue()

    def pump():
        while True:
            try:
                b = read_one()
            except OSError:
                b = b""
            chunks.put(b)
            if not b:
                return
    threading.Thread(target=pump, daemon=True).start()

    out, typed, deadline = b"", False, time.monotonic() + 150
    while time.monotonic() < deadline:
        try:
            b = chunks.get(timeout=0.5)
        except queue.Empty:
            continue
        if not b:
            break
        out += b
        text = out.decode("utf-8", errors="replace")
        if not typed and "[phone] WhatsApp" in text and "type the code and press Enter" in text:
            code = text.split("[phone] WhatsApp from AirMenus: ")[1][:6]
            write(f"{code}\n".encode())        # what you'd do: read it off your phone, type it
            typed = True
    try:
        status = proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
        if mode == "tty":
            os.close(fd)
    text = out.decode("utf-8", errors="replace")
    print(text[-3000:])
    assert "Traceback" not in text and "UnicodeEncodeError" not in text
    assert typed, "the bot never asked for the OTP"
    assert "Typed the OTP from terminal" in text
    assert "confirmed [09:30 PM @ Table for 4" in text
    assert "[mock] paid bookings: [('Table for 4', '21:30', 4, 'Asha Rao')]" in text
    assert status == 0


def test_dashboard_book_with_wrong_then_right_otp(tmp_path):
    from webui.server import create_app
    mock = MockAirMenus(profile_dir=tmp_path / "profile").apply()
    try:
        d = pick_date(mock, "Table for 2", "21:30")
        cfg = tmp_path / "config.yaml"
        cfg.write_text("{}\n", encoding="utf-8")
        client = TestClient(create_app(config_path=str(cfg)))
        assert client.get("/").status_code == 200
        plan = client.post("/api/plan", json={"google_url": mock.url, "date": d.isoformat(), "times": "21:30",
                                              "party_size": 2}).json()
        assert plan["ok"] and plan["options"][0].startswith("09:30 PM @ Table for 2")
        r = client.post("/api/book", json={
            "google_url": mock.url, "date": d.isoformat(), "times": "21:30", "party_size": 2, "headless": True,
            "rounds": 1, "guest_info": {"name": "Asha Rao", "phone": "9876543210", "email": "asha@example.com"}})
        assert r.status_code == 200, r.text
        deadline = time.monotonic() + 90
        while mock.whatsapp_code is None and time.monotonic() < deadline:
            time.sleep(0.3)
        assert mock.whatsapp_code, "no OTP was sent"
        assert client.post("/api/otp", json={"code": "111111"}).json() == {"ok": True}   # a typo first
        time.sleep(3)
        assert client.post("/api/otp", json={"code": mock.whatsapp_code}).json() == {"ok": True}
        state = {}
        while time.monotonic() < deadline:
            state = client.get("/api/state").json()
            if state.get("result"):
                break
            time.sleep(0.5)
        print(json.dumps(state, indent=1))
        assert state["result"]["status"] == "confirmed", state
        assert [(b["group"], b["count"]) for b in mock.paid()] == [("Table for 2", 2)]
        assert mock.otp_sends == ["whatsapp"]        # typing the code yourself: no SMS switch needed
    finally:
        mock.restore()
