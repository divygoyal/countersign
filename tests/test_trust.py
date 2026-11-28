from pathlib import Path

import pytest

from countersign.trust import ALLOWED_MINTERS, MINT_KEY, Trusted, TrustError, Untrusted, mint, require_trusted


def test_trusted_cannot_be_forged():
    with pytest.raises(TrustError):
        Trusted("GB82WEST12345698765432", "an email said so")
    with pytest.raises(TrustError):
        mint("GB82WEST12345698765432", "an email said so", object())


def test_money_slots_take_only_trusted_values():
    payee = mint("GB82WEST12345698765432", "vendor_master:V-001", MINT_KEY)
    assert require_trusted(payee, "payee account").value == "GB82WEST12345698765432"
    with pytest.raises(TrustError):
        require_trusted(Untrusted("GB15ATTACKER0000000000", "email:42"), "payee account")
    with pytest.raises(TrustError):
        require_trusted("GB15ATTACKER0000000000", "payee account")


def test_only_the_ledger_can_mint():
    """Build fails if any module other than the ledger even mentions the mint key."""
    src = Path(__file__).resolve().parents[1] / "src"
    offenders = [
        f.relative_to(src).as_posix()
        for f in src.rglob("*.py")
        if f.relative_to(src).as_posix() not in ALLOWED_MINTERS and "MINT_KEY" in f.read_text(encoding="utf-8")
    ]
    assert offenders == []
