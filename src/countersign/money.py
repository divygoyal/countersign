"""Money is a whole number of the smallest unit everywhere. A float never touches an amount.

The smallest unit is the cent. The code calls it "pence" (amount_pence, parse to pence):
the demo business kept its books in pounds until the last day, and the field names stayed.

The Reader (an LLM) only *transcribes* amounts as printed ("$1,312.00").
This module turns them into pence, and it refuses anything it can't parse
cleanly instead of guessing.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

# U+FFFD is what a damaged "£" often decodes to (see Trap Pack file 07).
_STRIP_PREFIXES = ("GBP", "USD", "EUR", "INR", "£", "$", "€", "₹", "�")
_CLEAN = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?")


class MoneyError(ValueError):
    """A printed amount that cannot be read without guessing."""


def parse_amount(text: str) -> int:
    """'$1,312.00' -> 131200.  '£40' -> 4000.  '(42.10)' -> -4210.  Raises MoneyError on anything odd."""
    if not isinstance(text, str):
        raise MoneyError(f"expected printed text, got {type(text).__name__}")
    s = text.strip().replace(" ", "").replace(" ", "")
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1]
    if s.startswith("-"):
        negative, s = True, s[1:]
    changed = True
    while changed:  # strip any stack of currency markers, e.g. "GBP£"
        changed = False
        for p in _STRIP_PREFIXES:
            if s.upper().startswith(p.upper()):
                s, changed = s[len(p):], True
    if s.startswith("-"):
        negative, s = True, s[1:]
    if not _CLEAN.fullmatch(s):
        raise MoneyError(f"not a clean amount: {text!r}")
    pence = int((Decimal(s.replace(",", "")) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return -pence if negative else pence


def try_parse(text: str | None) -> int | None:
    """parse_amount, but None for missing or unreadable values (the caller records why)."""
    if text is None:
        return None
    try:
        return parse_amount(text)
    except MoneyError:
        return None


SYMBOL = "$"  # what fmt() prints. Each run sets it from the owner's rulebook: currency_symbol in policy/rules.toml


def use_symbol(symbol: str) -> None:
    """A run calls this once, with the owner's currency symbol, so every amount it prints uses it."""
    global SYMBOL
    if symbol:
        SYMBOL = symbol


def fmt(pence: int, symbol: str | None = None) -> str:
    """131200 -> '$1,312.00'."""
    symbol = SYMBOL if symbol is None else symbol
    sign = "-" if pence < 0 else ""
    p = abs(int(pence))
    return f"{sign}{symbol}{p // 100:,}.{p % 100:02d}"
