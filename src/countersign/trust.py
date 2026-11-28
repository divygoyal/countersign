"""Typed trust: the model never decides where money goes.

Every value that can decide WHERE money goes (a bank account), WHO receives a
message (an email address) or HOW MUCH is paid must be `Trusted`. A Trusted
value can only be minted by the ledger, from records the owner entered. Text
the agent read (emails, PDFs, web pages, transcripts) is at best `Untrusted`.

Python can't make a constructor truly private, so this is enforced twice:
  1. `Trusted.__post_init__` refuses to build without the ledger's mint key.
  2. tests/test_trust.py scans the source tree and fails the build if any
     module outside ALLOWED_MINTERS even mentions the mint key.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

T = TypeVar("T")

# Modules allowed to mint Trusted values. Checked by tests/test_trust.py.
ALLOWED_MINTERS = ("countersign/trust.py", "countersign/services/ledger.py")


class TrustError(TypeError):
    """Untrusted data tried to cross into a slot that only trusted records may fill."""


class _MintKey:
    __slots__ = ()

    def __repr__(self) -> str:
        return "<ledger-mint-key>"


MINT_KEY = _MintKey()


@dataclass(frozen=True)
class Trusted(Generic[T]):
    """A value that came from the owner's own records (vendor master, POs, rules)."""

    value: T
    source: str
    _key: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._key is not MINT_KEY:
            raise TrustError("Trusted values can only be minted by the ledger")

    def to_json(self) -> dict:
        return {"value": self.value, "trust": "trusted", "source": self.source}


@dataclass(frozen=True)
class Untrusted(Generic[T]):
    """A value read from outside: an email, an attachment, a web page, a tool result."""

    value: T
    source: str

    def to_json(self) -> dict:
        return {"value": self.value, "trust": "untrusted", "source": self.source}


def mint(value: T, source: str, key: Any) -> Trusted[T]:
    if key is not MINT_KEY:
        raise TrustError("only the ledger holds the mint key")
    return Trusted(value, source, key)


def require_trusted(value: Any, what: str) -> Trusted:
    """Gatekeeper for money-moving slots: payee account, recipient address, amount."""
    if not isinstance(value, Trusted):
        raise TrustError(f"{what} must come from the owner's records, not from {type(value).__name__}")
    return value
