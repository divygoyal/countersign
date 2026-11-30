"""Owner alerts laid out for a chat: the same words as the email, as a headline, facts and bullets.

Found by the first live run: in Telegram every alert arrived as one block of prose, and the owner
said it was hard to read. The card only rearranges text; these tests hold it to that.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from countersign.chatcard import LIMIT, card, plain

NIGHT = Path(__file__).parent.parent / "traces" / "demo-night-claude-opus-5-5" / "trace.jsonl"
POUNDS = Path(__file__).parent.parent / "traces" / "live-telegram-approve" / "trace.jsonl"  # recorded before the move to dollars


def _alerts(trace: Path = NIGHT) -> dict[str, str]:
    """The alerts a real recorded night sent the owner, as (subject -> body without the email footer)."""
    out = {}
    for line in trace.read_text(encoding="utf-8").splitlines():
        e = json.loads(line)
        if e["kind"] == "email.sent" and e["data"].get("kind") == "owner_alert":
            out[e["data"]["subject"]] = e["data"]["body"].split("\n\n--\n")[0]
    return out


def test_an_approval_reads_as_amount_payee_reasons_and_date():
    subject, body = next((s, b) for s, b in _alerts().items() if s.startswith("Approval needed"))
    lines = card(subject, body).split("\n")
    assert lines[0] == "🟡 <b>Approval needed</b>"
    assert lines[1] == "<b>$6,200.00</b> to <b>Crema Machine Services</b>"
    bullets = [ln for ln in lines if ln.startswith("• ")]
    assert bullets == ["• this supplier is set to ask you first", "• it is over your $2,500.00 per-payment limit"]  # the $0 limit says nothing
    assert "Pays <b>Thu 24 Dec</b>, to the account on file." in lines  # Fri 25 Dec is a bank holiday
    assert lines[-1] == "<code>PAY-0004</code> · code <code>64f40c8828f1</code>"
    assert "countersign approve" not in card(subject, body)  # the button does that; a terminal command is noise in a chat


def test_each_failed_check_gets_its_own_line_even_when_a_detail_has_semicolons():
    subject, body = next((s, b) for s, b in _alerts().items() if "C-0006" in s and s.startswith("Needs you"))
    text = card(subject, body)
    lines = text.split("\n")
    assert lines[0] == "⚠️ <b>Tampered document</b>" and lines[1] == "From <b>beanimp0rt.test</b> · case C-0006"
    bullets = [ln for ln in lines if ln.startswith("• ")]
    assert [re.match(r"• <b>(.*?)</b>", b).group(1) for b in bullets] == ["Sender", "Reply-To", "Hidden text", "Bank details"]
    assert "; not a domain on file" in bullets[0]  # the semicolon inside the Sender detail did not start a new line
    assert lines[-1] == "✅ Nothing has been paid."


def test_the_morning_report_becomes_sections_with_bullets():
    alerts = _alerts()
    text = card("Overnight accounts-payable report", alerts["Overnight accounts-payable report"])
    assert text.startswith("☀️ <b>Morning report</b>\nCobble Lane Coffee Roasters Ltd (fictional) · Friday 04 December 2026")
    assert "✅ <b>Paid</b> · 2 bills, $942.00 (early-payment discounts taken: $10.80)" in text
    assert "📅 <b>Scheduled for later</b> · 1\n• Northgrid Energy: $1,306.38 on Fri 18 Dec" in text
    assert "🟡 <b>Waiting for your approval</b> · 1\n• Crema Machine Services: $6,200.00\n" in text
    assert "🛑 <b>Stopped as suspected fraud</b> · 3, $28,850.00" in text
    assert "• “Updated bank details invoice BI-7781” (sender, reply-to, hidden text, bank details)" in text
    assert text.endswith("<i>Model calls: 27, cost $0.23. Payment proposals refused by the gate: 0.</i>")
    assert "bill(s)" not in text and "countersign approve" not in text and "hidden_content" not in text


def test_nothing_is_added_or_lost():
    """Every amount, payment id and case id in an alert is still in its card, and the card names no new one.
    Two things are left out on purpose: a limit of 0.00, which only means "always ask", and the terminal
    command in the morning report (`countersign approve PAY-…`), because the approval alert has a button."""
    facts = re.compile(r"[\d,]+\.\d\d|PAY-\d{4}|C-\d{4}")
    for subject, body in _alerts().items():
        said, written = set(facts.findall(plain(card(subject, body)))), set(facts.findall(subject + "\n" + body))
        assert said <= written, subject
        lost = written - said - {"0.00"}
        if subject.startswith("Overnight"):
            lost = {x for x in lost if not x.startswith("PAY-")}
        assert not lost, (subject, lost)


def test_a_run_recorded_in_pounds_keeps_its_pounds():
    """The card takes the currency symbol from the alert's own headline, never from today's settings.
    A run recorded while the demo business kept its books in pounds must not turn into dollars when shown again."""
    subject, body = next((s, b) for s, b in _alerts(POUNDS).items() if s.startswith("Approval needed"))
    text = card(subject, body)
    assert "<b>£6,200.00</b> to <b>Crema Machine Services</b>" in text
    assert "• it is over your £2,500.00 per-payment limit" in text and "$" not in text


def test_text_from_an_email_can_never_become_markup():
    text = card("Needs you: impersonation (case C-0001)",
                "Case C-0001: message from evil.test with subject [<b>PAY NOW</b> & <a href='x'>click</a>].\n"
                "What the checks found: sender: <i>not</i> on file.\nNothing has been paid.")
    assert "<b>PAY NOW</b>" not in text and "<a " not in text and "<i>not</i>" not in text
    assert "&lt;b&gt;PAY NOW&lt;/b&gt; &amp; &lt;a href='x'&gt;click&lt;/a&gt;" in text
    assert set(re.findall(r"</?([a-z]+)", text)) <= {"b", "i", "code"}  # only our own three tags
    assert "<b>PAY NOW</b> & <a href='x'>click</a>" in plain(text)    # and the plain form gives the words back as written


def test_an_alert_of_an_unknown_shape_still_goes_out_readable():
    assert card("Held for you: case C-0003", "Case C-0003 was held because the Clerk did not close the case. "
                "Before that, the Clerk had done: file document. Nothing has been paid.").split("\n") == [
        "⚠️ <b>Held for you</b>", "case C-0003", "", "Case C-0003 was held because the Clerk did not close the case.",
        "• Before that, the Clerk had done: file document.", "", "✅ Nothing has been paid."]
    assert card("Payment held: £412.80", "Payment PAY-0001 was not released: the bank said no.").split("\n")[:2] == [
        "⚠️ <b>Payment held</b>", "<b>£412.80</b>"]
    assert card("Something new", "") == "⚠️ <b>Something new</b>"
    assert card("Approval needed: no amount here", "words that fit no pattern").startswith("🟡 <b>Approval needed</b>")
    assert card("", "") == "⚠️ <b></b>"


def test_a_very_long_alert_is_cut_at_a_line_not_mid_word():
    text = card("Overnight accounts-payable report", "Overnight report, Co, Friday\n\n" + "\n".join(f"  - item {i} " + "x" * 60 for i in range(200)))
    assert len(text) <= LIMIT + 2 and text.endswith("\n…") and text.split("\n")[-2].startswith("• item ")


def test_the_dashboards_phone_preview_draws_the_same_cards():
    """The page has its own copy of these rules, in JavaScript. Run it on the same alerts and compare.
    Skipped where Node isn't installed; CI has it."""
    import html
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node isn't installed here")
    root = Path(__file__).parent.parent
    alerts = list(_alerts().items()) + list(_alerts(POUNDS).items()) + [
        ("Held for you: case C-0003", "Case C-0003 was held because the Clerk did not close the case. Before that, the Clerk had done: "
                                      "file document. Nothing has been paid."),
        ("Payment held: £412.80", "Payment PAY-0001 was not released: the bank said no."),
        ("Needs you: impersonation (case C-0001)", "Case C-0001: message from evil.test with subject [<b>PAY</b> & co].\n"
                                                   "What the checks found: sender: not on file; reply_to: goes elsewhere.\nNothing has been paid."),
        ("Something new", ""),
    ]
    r = subprocess.run([node, str(root / "tests" / "support" / "cards_from_page.mjs"),
                        str(root / "src" / "countersign" / "dashboard" / "static" / "index.html")],
                       input=json.dumps(alerts), capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    from_page = json.loads(r.stdout)
    for (subject, body), page_card in zip(alerts, from_page, strict=True):
        # the page escapes quotes as well as < > &, which shows the same on screen
        assert html.unescape(page_card) == html.unescape(card(subject, body)), subject


def test_limits_with_or_without_a_currency_symbol_read_the_same():
    """Newer runs write "($2,500.00)", older ones "(2,500.00)". Both become the same bullet."""
    from countersign.chatcard import _reason

    assert _reason("amount is over the owner's per-payment limit ($2,500.00)", "$") == "it is over your $2,500.00 per-payment limit"
    assert _reason("amount is over the owner's per-payment limit (2,500.00)", "$") == "it is over your $2,500.00 per-payment limit"
    assert _reason("amount is over this supplier's auto-pay limit (£0.00)", "$") is None  # zero just means "always ask"
