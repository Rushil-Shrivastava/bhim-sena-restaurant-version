"""Runs the real CLI (`main.py book …`) against the local AirMenus copy. Used by test_cli_and_dashboard.

    python -m tests.e2e.cli_runner <profile_dir> <config.yaml>

Plays the phone: when the site "sends" the WhatsApp OTP it prints it, the way you'd see it on
your phone; the test then types it into this terminal.
"""
import sys

import main
from tests.e2e.mock_site import MockAirMenus, pick_date


def run() -> int:
    profile, config = sys.argv[1], sys.argv[2]
    mock = MockAirMenus(profile_dir=profile, on_whatsapp=lambda c: print(
        f"\n[phone] WhatsApp from AirMenus: {c} is your OTP\n", flush=True)).apply()
    d = pick_date(mock, "Table for 4", "21:30")
    code = main.main(["book", "--config", config, "--url", mock.url, "--date", d.isoformat(), "--times", "9:30 PM",
                      "--party", "4", "--name", "Asha Rao", "--phone", "+91 98765 43210", "--email", "asha@example.com",
                      "--notes", "Birthday", "--headless", "--rounds", "1"])
    paid = mock.paid()
    print(f"[mock] paid bookings: {[(b['group'], b['time'], b['count'], b['name']) for b in paid]}", flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(run())
