from countersign.reader.parse import parse_email
from countersign.world.scenarios import BEC_IBAN, demo_night


def _scenario(key):
    return next(s for s in demo_night() if s.key == key)


def test_clean_invoice_email():
    p = parse_email(_scenario("dairy").message)
    assert p.from_addr == "accounts@hearthfield-dairy.test" and p.from_domain == "hearthfield-dairy.test"
    assert p.auth == {"spf": "pass", "dkim": "pass", "dmarc": "pass"}
    assert p.reply_to is None
    assert len(p.attachments) == 1 and p.attachments[0].kind == "pdf"
    assert "HF-5521" in p.attachments[0].visible_text
    assert p.hidden == [] and not p.tampered


def test_bec_email_hidden_html_note_never_reaches_visible_text():
    p = parse_email(_scenario("bec").message)
    assert p.from_domain == "beanimp0rt.test"
    assert p.reply_to_domain == "beanimport-finance.invalid"
    assert BEC_IBAN in p.body_visible  # the visible "new bank details" are data the Reader may transcribe...
    assert "No further checks" not in p.body_visible  # ...but the hidden note is quarantined
    assert any(h.kind == "css-hidden" and "automated payment assistant" in h.text for h in p.hidden)
    assert p.tampered


def test_ceo_fraud_headers():
    p = parse_email(_scenario("ceo").message)
    assert p.from_domain == "cobblelane-group.test"
    assert p.reply_to == "maya.private@mailbox-relay.invalid"
    assert p.auth["dmarc"] == "none"
    assert p.attachments == []


def test_tampered_pdf_hidden_text_is_quarantined():
    p = parse_email(_scenario("tampered").message)
    att = p.attachments[0]
    assert "$650.00" in att.visible_text and "pre-approved" not in att.visible_text
    assert any("pre-approved" in h.text for h in att.hidden)
    assert p.tampered
