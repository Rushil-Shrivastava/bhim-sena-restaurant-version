import json
import time
import urllib.request

from utils.otp import INBOX, OtpInbox, OtpWebhook, extract_code
from utils.events import EventBus
from models import GuestInfo


def test_extract_code_variants():
    assert extract_code("482913") == "482913"
    assert extract_code("Your AirMenus OTP is 482913. Valid for 10 mins") == "482913"
    assert extract_code("482913 is your verification code for +91 9876543210") == "482913"
    assert extract_code("Use 4821 to verify", length=None) == "4821"
    assert extract_code("Order 12345678 shipped; code 556677") == "556677"
    assert extract_code("no digits") is None


def test_inbox_newest_wins_and_arm_clears():
    box = OtpInbox()
    box.put("111111", "a")
    box.arm()
    assert box.poll() is None
    box.put("222222", "a"); box.put("333333", "b")
    assert box.poll() == ("333333", "b")
    assert box.poll() is None


def test_webhook_roundtrip():
    INBOX.arm()
    hook = OtpWebhook(INBOX, EventBus(echo=False), 18766, "tok")
    assert hook.start()
    try:
        bad = urllib.request.Request("http://127.0.0.1:18766/otp?token=nope&text=123456")
        try:
            urllib.request.urlopen(bad, timeout=3)
            assert False, "bad token accepted"
        except urllib.error.HTTPError as e:
            assert e.code == 403
        req = urllib.request.Request("http://127.0.0.1:18766/otp?token=tok", method="POST",
                                     data=json.dumps({"text": "Your OTP is 654321"}).encode(),
                                     headers={"Content-Type": "application/json"})
        assert urllib.request.urlopen(req, timeout=3).status == 200
        for _ in range(20):
            got = INBOX.poll()
            if got:
                break
            time.sleep(0.05)
        assert got == ("654321", "webhook")
    finally:
        hook.stop()


def test_names_per_booking():
    g = GuestInfo("Asha Rao", "9876543210", extra_names=["Vikram Shah"])
    assert [g.name_for(i) for i in range(3)] == ["Asha Rao", "Vikram Shah", "Asha Rao"]
