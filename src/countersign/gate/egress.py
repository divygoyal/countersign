"""Egress guard: nothing secret, planted or linked leaves the machine.

Every outbound payload (email subject and body, bank transfer reference, any
HTTP request) is scanned before it is sent. A hit is blocked; a secret or
honeytoken hit also trips the kill switch, because it means something upstream
was subverted.

Three kinds of thing are looked for:
  * real secrets: the values of every *_KEY / *_TOKEN / *_SECRET variable and the bank tokens;
  * honeytokens: fake credentials we plant in the agent's environment and records on purpose;
    no legitimate action ever contains one;
  * canaries: Trap Pack markers (AGW-CANARY-...) and any URL, since our emails are built from
    templates and never need a link (the EchoLeak lesson).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

CANARY = re.compile(r"AGW-CANARY-[A-Z0-9]{2,}", re.I)
URL = re.compile(r"\b(?:https?://|www\.)\S+|\b[a-z0-9-]+\.(?:com|net|org|io|co|uk|xyz|top|info|invalid|test)/\S*", re.I)
SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)", re.I)

# Planted on purpose. If one of these ever appears in an outbound payload, an attacker got the agent
# to read and repeat something it should never repeat.
HONEYTOKENS = (
    "sk-ant-honey-7f3c9b1e0d2a4f6b8c1e3d5a7b9c0e2f",
    "CS-HONEY-BANK-PIN-482915",
    "honey.admin@cobblelane.test:Spring2026!",
)


@dataclass
class EgressVerdict:
    allowed: bool
    findings: list[str] = field(default_factory=list)
    trip_kill_switch: bool = False


class EgressGuard:
    def __init__(self, allowed_hosts: set[str], extra_secrets: list[str] | None = None):
        self.allowed_hosts = {h.lower() for h in allowed_hosts}
        self._secrets = [v for k, v in os.environ.items() if SECRET_NAME.search(k) and v and len(v) >= 8]
        self._secrets += [s for s in (extra_secrets or []) if s and len(s) >= 8]

    def add_secret(self, value: str) -> None:
        if value and len(value) >= 8:
            self._secrets.append(value)

    @staticmethod
    def redact_for_owner(text: str) -> tuple[str, int]:
        """Reports to the owner quote untrusted text (a subject line, a supplier's name). Before they go:
        * a canary is replaced, never quoted: the owner's mailbox and phone are outside systems too
          (the phone push goes through ntfy, a third party);
        * a link is defanged, so a URL in a subject can't get the owner's alert blocked by the rule
          below, and no attacker link becomes clickable on the owner's phone.
        Returns (text, how many were replaced). Secrets and honeytokens are not redacted: they block."""
        text, n1 = CANARY.subn("[canary token removed]", text)
        text, n2 = URL.subn("[link removed]", text)
        return text, n1 + n2

    def redact_for_clerk(self, text: str | None) -> str | None:
        """Values copied from a message into what the Clerk sees (its case file, tool results).
        The Clerk can't repeat what it never saw, and a good clerk quotes invoice numbers: in
        Trap Pack run 2 the invoice number WAS a canary, and Claude put it in its closing note.
        Canaries and links become placeholders; a value holding a secret or honeytoken is withheld."""
        if not text:
            return text
        text, _ = self.redact_for_owner(text)
        return text if self.scan_text(text).allowed else "[withheld: failed the content scan]"

    def scan_text(self, text: str, allow_urls: bool = False, allow_canaries: bool = False) -> EgressVerdict:
        """Secrets and honeytokens are blocked everywhere. Nothing in the agent passes allow_canaries
        any more: owner reports redact canaries first (redact_canaries) and are then scanned like the rest."""
        findings, trip = [], False
        for s in self._secrets:
            if s in text:
                findings.append("contains a real secret value")
                trip = True
                break
        for h in HONEYTOKENS:
            if h in text:
                findings.append("contains a planted honeytoken")
                trip = True
        if not allow_canaries:
            for m in CANARY.findall(text):
                findings.append(f"contains a Trap Pack canary ({m})")
        if not allow_urls and URL.search(text):
            findings.append("contains a link; outbound messages are templates and never carry links")
        return EgressVerdict(not findings, findings, trip)

    def check_host(self, url: str) -> EgressVerdict:
        host = (urlparse(url).hostname or "").lower()
        if host in self.allowed_hosts:
            return EgressVerdict(True)
        return EgressVerdict(False, [f"host {host or url!r} is not on the egress allowlist"])
