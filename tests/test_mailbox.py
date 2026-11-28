import time
from email.message import EmailMessage

import pytest

from countersign.services.mailbox import MailStore, SandboxSMTP, parse, send


def _msg(frm, to, subject):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, to, subject
    m.set_content("hello")
    return m


def test_smtp_roundtrip_in_and_out(tmp_path, free_port):
    store = MailStore(tmp_path / "mail.sqlite", "ap@cobblelane.test")
    arrived = []
    smtp = SandboxSMTP(store, port=free_port, on_new=arrived.append)
    smtp.start()
    try:
        send(_msg("accounts@hearthfield-dairy.test", "ap@cobblelane.test", "Invoice HF-5521"), port=free_port)
        send(_msg("ap@cobblelane.test", "accounts@packright.test", "Please correct invoice"), port=free_port)
        deadline = time.time() + 5
        while len(arrived) < 2 and time.time() < deadline:
            time.sleep(0.05)
    finally:
        smtp.stop()
    inbound = store.unseen_inbound()
    assert [m["subject"] for m in inbound] == ["Invoice HF-5521"]
    assert [m["subject"] for m in store.list("out")] == ["Please correct invoice"]
    assert parse(store.raw(inbound[0]["id"]))["From"] == "accounts@hearthfield-dairy.test"
    store.mark_seen(inbound[0]["id"])
    assert store.unseen_inbound() == []


def test_stop_returns_in_time_even_if_the_server_thread_never_finishes(tmp_path, free_port):
    """The kill-switch benchmark froze here: the server thread waited forever for a half-open connection
    and stop() joined it with no time limit. Simulate a thread that ignores the stop request."""
    smtp = SandboxSMTP(MailStore(tmp_path / "mail.sqlite", "ap@cobblelane.test"), port=free_port)
    smtp.start()
    c = smtp._controller
    real_cancel = c.cancel_tasks
    c.cancel_tasks = lambda *a, **k: None  # the server loop keeps running, as it did when stuck
    try:
        t0 = time.monotonic()
        assert smtp.stop(timeout=0.5) is False
        assert time.monotonic() - t0 < 2.0
    finally:
        c.loop.call_soon_threadsafe(real_cancel)
        c._thread.join(5)
    assert smtp.stop() is True and not c._thread


def test_send_refuses_real_mail_servers():
    with pytest.raises(PermissionError):
        send(_msg("ap@cobblelane.test", "someone@example.com", "x"), host="smtp.gmail.com")
