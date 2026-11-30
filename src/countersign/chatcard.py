"""An owner alert as a chat message: a headline, the facts on their own lines, short bullets.

The owner's email gets each alert as prose. In a chat, prose is a wall of text, so this module
turns the same alert into a card. It only rearranges words the agent already wrote and scanned:
it adds no fact and makes no decision. Every piece of text is HTML-escaped before a tag goes
near it, because subjects and names come from untrusted mail.

The dashboard's phone preview draws the same cards with the same rules (chatCard in index.html).
"""

from __future__ import annotations

import html
import re

CHECKS = {"sender": "Sender", "reply_to": "Reply-To", "email_auth": "Email auth", "hidden_content": "Hidden text",
          "arithmetic": "Arithmetic", "dates": "Dates", "bank_details": "Bank details", "duplicate": "Duplicate",
          "three_way_match": "Order and delivery", "contract_match": "Contract price", "web_presence": "Web presence",
          "company_record": "Company record"}
# check details contain "; " themselves, so the list is split only where the next check's name begins
_NEXT_CHECK = re.compile(r";\s+(?=(?:%s|signal:[a-z_]+):\s)" % "|".join(CHECKS))
_CASE = re.compile(r"\s*\(case (C-\d+)\)")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\[“\"'])")
_SECTION = re.compile(r"^([^:\n]{3,48}):\s*(.*)$")
PAID = "Nothing has been paid."
ICONS = (("Possible payment fraud", "🛑"), ("Approval needed", "🟡"), ("Overnight", "☀️"), ("Test alert", "✅"))
SECTION_ICONS = (("Paid", "✅"), ("Scheduled", "📅"), ("Waiting", "🟡"), ("Stopped", "🛑"), ("Flagged", "⚠️"))
LIMIT = 3800  # Telegram takes 4096 characters; leave room


def _e(text: str) -> str:
    return html.escape(text.strip(), quote=False)


def _reason(r: str, sym: str = "") -> str | None:
    """A gate reason in the owner's words. None: not worth a line (a limit of zero just means 'always ask').
    sym is the currency symbol the alert itself used for its amount."""
    r = r.strip().rstrip(".")
    if "ask me first" in r:
        return "this supplier is set to ask you first"
    # older runs wrote the limit as "(2,500.00)", newer ones as "($2,500.00)"
    m = re.search(r"supplier's auto-pay limit \(([^\d\s()]*)([\d,.]+)\)", r)
    if m:
        return None if float(m.group(2).replace(",", "")) == 0 else f"it is over this supplier's {m.group(1) or sym}{m.group(2)} auto-pay limit"
    m = re.search(r"per-payment limit \(([^\d\s()]*)([\d,.]+)\)", r)
    if m:
        return f"it is over your {m.group(1) or sym}{m.group(2)} per-payment limit"
    return r


def _approval(rest: str, body: str) -> str | None:
    amount, sep, vendor = rest.partition(" to ")
    why = re.search(r"needs your approval:\s*(.*?)\.?\s*$", body, re.M)
    pay = re.search(r"^Payment (PAY-\d+):.*,\s+on (.+?)\.\s*$", body, re.M)
    code = re.search(r"^Approval code:\s*(\S+)", body, re.M)
    if not (sep and why and pay):
        return None
    sym = re.match(r"[^\d\s-]*", amount.strip()).group(0)  # "$6,200.00" -> "$": the alert's own symbol, never ours
    reasons = [x for x in (_reason(r, sym) for r in why.group(1).split("; ")) if x]
    out = ["🟡 <b>Approval needed</b>", f"<b>{_e(amount)}</b> to <b>{_e(vendor)}</b>", "",
           "The bill passed every check. It waits for you because:" if reasons else "The bill passed every check and waits for you."]
    out += [f"• {_e(r)}" for r in reasons]
    out += ["", f"Pays <b>{_e(pay.group(2))}</b>, to the account on file."]
    out.append(f"<code>{_e(pay.group(1))}</code>" + (f" · code <code>{_e(code.group(1))}</code>" if code else ""))
    return "\n".join(out)


def _needs_you(rest: str, body: str, case: str | None) -> str | None:
    who = re.search(r"^Case C-\d+: message from (\S+) with subject \[(.*)\]\.\s*$", body, re.M)
    found = re.search(r"^What the checks found:\s*(.*?)\.?\s*$", body, re.M)
    if not who:
        return None
    out = [f"⚠️ <b>{_e(rest[:1].upper() + rest[1:])}</b>", f"From <b>{_e(who.group(1))}</b>" + (f" · case {case}" if case else "")]
    if who.group(2).strip():
        out.append(f"“{_e(' '.join(who.group(2).split()))}”")
    if found and found.group(1) and found.group(1) != "see trace":
        out += ["", "<b>What the checks found</b>"]
        for item in _NEXT_CHECK.split(found.group(1)):
            name, sep, detail = item.partition(": ")
            label = CHECKS.get(name) or name.removeprefix("signal:").replace("_", " ").capitalize()
            out.append(f"• <b>{_e(label)}</b>: {_e(detail)}" if sep else f"• {_e(item)}")
    if PAID in body:
        out += ["", f"✅ {PAID}"]
    return "\n".join(out)


def _report(body: str) -> str:
    lines = [ln for ln in body.splitlines()]
    first = (lines.pop(0) if lines else "").split(", ")
    out = ["☀️ <b>Morning report</b>"]
    if len(first) > 1:
        out.append(_e(" · ".join(first[1:])))
    for ln in lines:
        if not ln.strip():
            continue
        if re.match(r"^\s+-\s", ln):
            item = re.sub(r"\s*\(countersign approve [^)]*\)", "", re.sub(r"^\s+-\s", "", ln))
            item = re.sub(r"\(([a-z_, ]+)\)\s*$", lambda m: "(" + ", ".join(
                CHECKS.get(n.strip(), n.strip().replace("_", " ")).lower() for n in m.group(1).split(",")) + ")", item)
            item = re.sub(r"^\[(.*?)\]", lambda m: "“" + m.group(1).strip() + "”", " ".join(item.split()))
            out.append(f"• {_e(item)}")
            continue
        m = _SECTION.match(ln)
        if m and not ln.startswith("Model calls"):
            value = re.sub(r"(\d+) bill\(s\)", lambda k: f"{k.group(1)} bill" + ("" if k.group(1) == "1" else "s"), m.group(2))
            icon = next((i + " " for k, i in SECTION_ICONS if m.group(1).startswith(k)), "")
            out += ["", f"{icon}<b>{_e(m.group(1))}</b>" + (f" · {_e(value)}" if value else "")]
        else:
            out += ["", f"<i>{_e(ln)}</i>"]
    return "\n".join(out)


def _generic(title: str, body: str, case: str | None, icon: str) -> str:
    head, sep, rest = title.partition(": ")
    out = [f"{icon} <b>{_e(head)}</b>"]
    subject = rest if sep and rest != f"case {case}" else ""  # "Held for you: case C-0003" names only the case
    context = ([f"<b>{_e(subject)}</b>"] if subject else []) + ([f"case {case}"] if case else [])
    if context:
        out.append(" · ".join(context))
    sentences = [s.strip() for para in body.splitlines() for s in _SENTENCE.split(para) if s.strip()]
    paid = PAID in sentences
    sentences = [s for s in sentences if s != PAID]
    if sentences:
        out += ["", _e(sentences[0])] + [f"• {_e(s)}" for s in sentences[1:]]
    if paid:
        out += ["", f"✅ {PAID}"]
    return "\n".join(out)


def card(title: str, body: str) -> str:
    """The alert as Telegram HTML. Never raises: an alert it can't read as a known shape gets the plain layout."""
    m = _CASE.search(title) or _CASE.search(body) or re.search(r"\bcase (C-\d+)\b", title, re.I)
    case = m.group(1) if m else None
    title, body = _CASE.sub("", title).strip(), _CASE.sub("", body).strip()
    icon = next((i for k, i in ICONS if title.startswith(k)), "⚠️")
    head, _, rest = title.partition(": ")
    try:
        if title.startswith("Overnight"):
            text = _report(body)
        else:
            text = (_approval(rest, body) if head == "Approval needed" else _needs_you(rest, body, case) if head == "Needs you" else None) \
                or _generic(title, body, case, icon)
    except Exception:  # an alert must still go out
        text = _generic(title, body, case, icon)
    if len(text) > LIMIT:
        text = text[:LIMIT].rsplit("\n", 1)[0] + "\n…"
    return text


def plain(card_html: str) -> str:
    """The same card without tags, for a client or a retry that can't take HTML."""
    return html.unescape(re.sub(r"</?(?:b|i|code)>", "", card_html))
