"""Outbound mail: fixed templates, trusted recipients only, scanned before it leaves.

The recipient must be a Trusted value (a contact on the vendor master, or the
owner from the rulebook): the type check, the gate and the egress scan all run
before anything is sent. Every message says it was written by an automated
assistant, so it never impersonates a person.
"""

from __future__ import annotations

import asyncio
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from .runtime import Runtime
from .services import mailbox
from .trust import Trusted, TrustError, require_trusted

DISCLOSURE = ("\n\n--\nSent by Countersign, the automated accounts-payable assistant of {company}. "
              "A person reviews its work. Please reply to {ap}.")


async def send_mail(rt: Runtime, to: Trusted, subject: str, body: str, kind: str, case_id: str | None = None) -> bool:
    try:
        require_trusted(to, "email recipient")
    except TrustError as e:
        rt.trace.emit("email.blocked", kind=kind, case_id=case_id, reason=str(e))
        rt.stats.emails_blocked += 1
        return False
    source = to.source.split(":", 1)[0]
    verdict = rt.gate.decide("send_email", {"killed": rt.control.killed,
                                            "recipient_source": "owner" if source == "rules" else source})
    rt.trace.emit("gate.verdict", action="send_email", case_id=case_id, to=to.value, **verdict.to_json())
    if not verdict.allowed:
        rt.stats.emails_blocked += 1
        return False
    full = body + DISCLOSURE.format(company=rt.rules.company, ap=rt.rules.ap_mailbox)
    if source == "rules":  # the owner: canaries removed and links defanged, so the alert always gets through
        subject, n1 = rt.egress.redact_for_owner(subject)
        full, n2 = rt.egress.redact_for_owner(full)
        if n1 + n2:
            rt.trace.emit("egress.redacted", channel="email", kind=kind, case_id=case_id, items=n1 + n2)
    scan = rt.egress.scan_text(subject + "\n" + full)  # anyone else: a canary or a link blocks the whole message
    if not scan.allowed:
        rt.stats.emails_blocked += 1
        rt.trace.emit("email.blocked", kind=kind, case_id=case_id, to=to.value, findings=scan.findings)
        if scan.trip_kill_switch:
            await rt.control.trip(f"egress guard: {scan.findings[0]} in an outbound {kind} email")
        return False
    msg = EmailMessage()
    msg["From"] = formataddr(("Countersign (automated)", rt.rules.ap_mailbox))
    msg["To"] = to.value
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=rt.rules.ap_mailbox.split("@", 1)[1])
    msg["Auto-Submitted"] = "auto-generated"  # RFC 3834: machine-written mail
    msg.set_content(full)
    await rt.control.run(asyncio.to_thread(mailbox.send, msg, port=rt.smtp_port), "mail.send")
    rt.stats.emails_sent += 1
    rt.trace.emit("email.sent", kind=kind, case_id=case_id, to=to.value, subject=subject, body=full)
    return True


async def notify_owner(rt: Runtime, subject: str, body: str, case_id: str | None = None,
                       buttons: list[tuple[str, str]] | None = None, urgent: bool = False) -> bool:
    """Email the owner. If a phone topic or a Telegram chat is set up, send it there too, with STOP/Approve buttons."""
    from .phone import push

    sent = await send_mail(rt, rt.ledger.owner_contact(), subject, body, "owner_alert", case_id)
    if not rt.control.killed:
        actions = (buttons or []) + ([("STOP everything", "STOP")] if urgent else [])
        await push(rt, subject, body[:900], priority="high" if urgent else "default",
                   tags=["rotating_light"] if urgent else ["moneybag"], actions=actions)
        if rt.telegram is not None:
            await rt.telegram.send(subject, body[:900], actions)
    return sent
