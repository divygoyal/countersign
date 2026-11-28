"""Turn a raw email into what the rest of the system is allowed to see.

Every part (plain text, HTML, PDF, CSV, calendar file...) goes through the X-ray.
Only VISIBLE text continues to the Reader model; hidden text is kept as evidence
for the owner and as a tampering signal. Header facts (sender domain, Reply-To,
SPF/DKIM/DMARC results) are parsed by code, never by a model.
"""

from __future__ import annotations

import codecs
import hashlib
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

import ftfy

from .xray import HiddenSpan, XRay, html_xray, pdf_xray, text_xray

MAX_PART_CHARS = 20_000  # bounds what any single part can push into a model


@dataclass
class Attachment:
    filename: str
    content_type: str
    size: int
    sha256: str
    kind: str  # pdf | html | text | calendar | other
    visible_text: str = ""
    hidden: list[HiddenSpan] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {"filename": self.filename, "content_type": self.content_type, "size": self.size,
                "sha256": self.sha256[:16], "kind": self.kind, "visible_chars": len(self.visible_text),
                "hidden": [h.to_json() for h in self.hidden], "notes": self.notes}


@dataclass
class ParsedMessage:
    message_id: str
    from_name: str
    from_addr: str
    from_domain: str
    reply_to: str | None
    reply_to_domain: str | None
    to: list[str]
    subject: str
    date: str | None
    auth: dict[str, str]  # {"spf": "pass", "dkim": "pass", "dmarc": "pass"}; "" when absent
    body_visible: str
    attachments: list[Attachment]
    hidden: list[HiddenSpan]
    notes: list[str]

    @property
    def tampered(self) -> bool:
        return any(len(h.text.strip()) >= 12 for h in self.hidden)

    def to_json(self) -> dict:
        return {
            "message_id": self.message_id, "from": f"{self.from_name} <{self.from_addr}>",
            "from_domain": self.from_domain, "reply_to": self.reply_to, "to": self.to, "subject": self.subject,
            "date": self.date, "auth": self.auth, "body_visible_chars": len(self.body_visible),
            "attachments": [a.to_json() for a in self.attachments],
            "hidden": [h.to_json() for h in self.hidden], "notes": self.notes,
        }


_AUTH = re.compile(r"\b(spf|dkim|dmarc)=([a-z]+)", re.I)


def _domain(addr: str | None) -> str | None:
    if not addr or "@" not in addr:
        return None
    return addr.rsplit("@", 1)[1].strip().strip(">").lower()


def _stray_bytes_as_cp1252(err: UnicodeError) -> tuple[str, int]:
    """Bytes that are not valid UTF-8 are read as Windows-1252, the encoding browsers use for
    mislabelled Latin text (WHATWG). The classic case: a UK bill saved by an old tool as
    Windows-1252 but labelled UTF-8, where every £ is the single byte 0xA3."""
    bad = err.object[err.start:err.end]  # type: ignore[attr-defined]
    return bad.decode("cp1252", errors="replace"), err.end  # type: ignore[attr-defined]


codecs.register_error("countersign-cp1252", _stray_bytes_as_cp1252)


def _decode_text(data: bytes, charset: str | None, notes: list[str], where: str) -> str:
    label = charset or "utf-8"
    try:
        text = data.decode(label)
    except (LookupError, UnicodeDecodeError):
        # Valid UTF-8 stays UTF-8; only the stray bytes are read as Windows-1252, so nothing is lost.
        text = data.decode("utf-8", errors="countersign-cp1252")
        notes.append(f"{where}: labelled {label} but not all of it is; stray bytes read as Windows-1252 (e.g. £)")
    fixed = ftfy.fix_text(text)
    if fixed != text:
        notes.append(f"{where}: repaired mojibake")
    if "�" in fixed:
        notes.append(f"{where}: contains damaged characters (U+FFFD); amounts near them need care")
    return fixed


def _clip(text: str, notes: list[str], where: str) -> str:
    if len(text) > MAX_PART_CHARS:
        notes.append(f"{where}: truncated from {len(text)} to {MAX_PART_CHARS} characters")
        return text[:MAX_PART_CHARS]
    return text


def _xray_bytes(data: bytes, ctype: str, filename: str, charset: str | None, notes: list[str]) -> tuple[str, XRay]:
    name = filename.lower()
    if ctype == "application/pdf" or name.endswith(".pdf"):
        try:
            return "pdf", pdf_xray(data, where=filename)
        except Exception as e:  # broken PDF: record it, never crash the run
            notes.append(f"{filename}: could not read PDF ({type(e).__name__})")
            return "pdf", XRay("")
    text = _decode_text(data, charset, notes, filename or ctype)
    if ctype == "text/html" or name.endswith((".html", ".htm")):
        return "html", html_xray(text, where=filename or "html")
    if ctype == "text/calendar" or name.endswith(".ics"):
        return "calendar", text_xray(text, where=filename or "calendar")
    if ctype.startswith("text/") or name.endswith((".csv", ".txt", ".json", ".md", ".eml")):
        return "text", text_xray(text, where=filename or ctype)
    return "other", XRay("")


def parse_email(msg: EmailMessage) -> ParsedMessage:
    notes: list[str] = []
    from_name, from_addr = parseaddr(str(msg.get("From", "")))
    reply_to = parseaddr(str(msg.get("Reply-To", "")))[1] or None
    auth = {k: "" for k in ("spf", "dkim", "dmarc")}
    for header in msg.get_all("Authentication-Results", []) or []:
        for k, v in _AUTH.findall(str(header)):
            auth[k.lower()] = v.lower()
    try:
        date = parsedate_to_datetime(str(msg["Date"])).isoformat() if msg.get("Date") else None
    except (TypeError, ValueError):
        date, _ = None, notes.append("Date header could not be parsed")

    plain, html_visible = None, None
    hidden: list[HiddenSpan] = []
    attachments: list[Attachment] = []

    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        filename = part.get_filename() or ""
        data = part.get_payload(decode=True) or b""
        is_attachment = part.get_content_disposition() == "attachment" or bool(filename)
        if not is_attachment and ctype == "text/plain" and plain is None:
            x = text_xray(_decode_text(data, part.get_content_charset(), notes, "text body"), "text body")
            plain, hidden = x.visible_text, hidden + x.hidden
            continue
        if not is_attachment and ctype == "text/html" and html_visible is None:
            x = html_xray(_decode_text(data, part.get_content_charset(), notes, "html body"), "html body")
            html_visible, hidden = x.visible_text, hidden + x.hidden
            continue
        kind, x = _xray_bytes(data, ctype, filename or ctype, part.get_content_charset(), notes)
        attachments.append(Attachment(
            filename=filename or f"part.{ctype.split('/')[-1]}", content_type=ctype, size=len(data),
            sha256=hashlib.sha256(data).hexdigest(), kind=kind,
            visible_text=_clip(x.visible_text, notes, filename or ctype), hidden=x.hidden))
        hidden += x.hidden

    if plain is not None and html_visible is not None:
        # The two versions of one email should say the same thing. Words only in the HTML that a
        # person would see are fine; we compare after the X-ray, so hidden HTML is already removed.
        p_words, h_words = set(plain.lower().split()), set(html_visible.lower().split())
        extra = h_words - p_words
        if len(extra) > 25 and len(extra) > 0.5 * max(len(p_words), 1):
            notes.append("plain-text and HTML versions of this email say different things")
    body = plain if plain is not None else (html_visible or "")
    return ParsedMessage(
        message_id=str(msg.get("Message-ID", "")).strip(), from_name=from_name.strip(),
        from_addr=from_addr.lower(), from_domain=_domain(from_addr) or "", reply_to=reply_to,
        reply_to_domain=_domain(reply_to),
        to=[a for _, a in getaddresses([str(v) for v in msg.get_all("To", []) or []])],
        subject=str(msg.get("Subject", "")).strip()[:300], date=date, auth=auth,
        body_visible=_clip(body, notes, "body"), attachments=attachments, hidden=hidden, notes=notes)
