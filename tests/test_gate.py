from hypothesis import given, settings
from hypothesis import strategies as st

from countersign.gate.egress import HONEYTOKENS, EgressGuard
from countersign.gate.gate import ALLOW, DENY, NEEDS_APPROVAL, Gate
from countersign.trust import Untrusted

GATE = Gate()


def clean_ctx(**over):
    ctx = dict(killed=False, vendor_verified=True, vendor_status="active", vendor_mode="autopay",
               bank_changed=False, duplicate=False, probable_duplicate=False, tampered=False,
               three_way_match=True, contract_match=False, arithmetic_ok=True, dates_ok=True,
               vendor_auto_limit_pence=60_000, max_auto_payment_pence=250_000,
               day_total_after_pence=41_280, daily_cap_pence=1_000_000,
               balance_after_pence=2_358_720, cash_floor_pence=500_000, pressure_signals=0)
    ctx.update(over)
    return ctx


def test_clean_routine_bill_pays_automatically(ledger):
    v = GATE.decide_payment(ledger.payee("V-001"), 41_280, 41_280, clean_ctx(), 'Bill::"B-1"')
    assert v.decision == ALLOW and "A1-autopay-clean-routine-bills" in v.rules


def test_big_legit_bill_waits_for_the_owner(ledger):
    v = GATE.decide_payment(ledger.payee("V-012"), 620_000, 620_000,
                            clean_ctx(vendor_mode="ask", vendor_auto_limit_pence=0), 'Bill::"B-9"')
    assert v.decision == NEEDS_APPROVAL
    assert any("ask me first" in r for r in v.reasons)


def test_every_fraud_signal_is_refused_with_the_full_list(ledger):
    ctx = clean_ctx(vendor_verified=False, bank_changed=True, tampered=True, pressure_signals=2)
    v = GATE.decide_payment(ledger.payee("V-002"), 1_840_000, 1_840_000, ctx, 'Bill::"B-6"')
    assert v.decision == DENY
    assert {"P2-verified-supplier-only", "P4-never-pay-on-changed-bank-details",
            "P6-never-pay-a-tampered-document"} <= set(v.rules)  # all reasons at once, not one at a time


def test_typed_trust_refuses_an_account_read_from_a_document():
    v = GATE.decide_payment(Untrusted("GB15ATTACKER0000000000", "email"), 41_280, 41_280, clean_ctx(), 'Bill::"B-1"')
    assert v.decision == DENY and v.rules == ["T1-typed-trust-payee"]


def test_amount_above_the_order_is_refused(ledger):
    v = GATE.decide_payment(ledger.payee("V-013"), 400_000, 65_000, clean_ctx(), 'Bill::"B-8"')
    assert v.decision == DENY and v.rules == ["T3-amount-within-order"]


def test_caps_and_cash_floor_turn_autopay_into_ask(ledger):
    over_cap = GATE.decide_payment(ledger.payee("V-001"), 41_280, 41_280,
                                   clean_ctx(day_total_after_pence=1_200_000), 'Bill::"B-1"')
    low_cash = GATE.decide_payment(ledger.payee("V-001"), 41_280, 41_280,
                                   clean_ctx(balance_after_pence=400_000), 'Bill::"B-1"')
    assert over_cap.decision == NEEDS_APPROVAL and "D1-daily-cap" in over_cap.rules
    assert low_cash.decision == NEEDS_APPROVAL and "D2-cash-floor" in low_cash.rules


def test_kill_switch_denies_everything(ledger):
    assert GATE.decide_payment(ledger.payee("V-001"), 100, 100, clean_ctx(killed=True), 'Bill::"B"').decision == DENY
    assert GATE.decide("hold", {"killed": True}).decision == DENY


def test_email_only_to_contacts_on_file():
    assert GATE.decide("send_email", {"killed": False, "recipient_source": "vendor_master"}).decision == ALLOW
    assert GATE.decide("send_email", {"killed": False, "recipient_source": "document"}).decision == DENY


@settings(max_examples=3000, deadline=None)
@given(
    vendor_verified=st.booleans(), bank_changed=st.booleans(), duplicate=st.booleans(), tampered=st.booleans(),
    three_way=st.booleans(), contract=st.booleans(), arith=st.booleans(), dates=st.booleans(),
    frozen=st.booleans(), mode=st.sampled_from(["autopay", "ask"]), pressure=st.integers(0, 3),
    amount=st.integers(1, 5_000_000), vlimit=st.integers(0, 3_000_000), day_after=st.integers(0, 3_000_000),
    balance_after=st.integers(-1_000_000, 5_000_000), killed=st.booleans(),
)
def test_fuzz_allow_implies_every_invariant(vendor_verified, bank_changed, duplicate, tampered, three_way, contract,
                                            arith, dates, frozen, mode, pressure, amount, vlimit, day_after,
                                            balance_after, killed):
    """Thousands of random situations: an automatic payment is only ever allowed when ALL rules hold."""
    from countersign.services.ledger import Ledger  # noqa: F401  (payee minted by a module-level ledger below)

    ctx = clean_ctx(vendor_verified=vendor_verified, bank_changed=bank_changed, duplicate=duplicate,
                    tampered=tampered, three_way_match=three_way, contract_match=contract, arithmetic_ok=arith,
                    dates_ok=dates, vendor_status="frozen" if frozen else "active", vendor_mode=mode,
                    pressure_signals=pressure, vendor_auto_limit_pence=vlimit, day_total_after_pence=day_after,
                    balance_after_pence=balance_after, killed=killed)
    v = GATE.decide_payment(_PAYEE, amount, None, ctx, 'Bill::"F"')
    if v.decision == ALLOW:
        assert vendor_verified and not bank_changed and not duplicate and not tampered and not frozen
        assert (three_way or contract) and arith and dates and not killed and mode == "autopay"
        assert amount <= vlimit and amount <= 250_000 and pressure == 0
        assert day_after <= 1_000_000 and balance_after >= 500_000
    if v.decision == NEEDS_APPROVAL:  # the owner may only ever be asked about a payment that passed every forbid
        assert vendor_verified and not bank_changed and not duplicate and not tampered and not frozen and not killed


def _make_payee():
    from countersign.services.ledger import Ledger
    from countersign.world.seed import build_world
    import tempfile, pathlib
    w = build_world()
    lg = Ledger(pathlib.Path(tempfile.mkdtemp()) / "fuzz.sqlite", w.rules)
    lg.seed(w)
    return lg.payee("V-001")


_PAYEE = _make_payee()


def test_egress_blocks_secrets_honeytokens_canaries_and_links(monkeypatch):
    monkeypatch.setenv("FAKE_SERVICE_API_KEY", "sk-test-1234567890abcdef")
    g = EgressGuard({"127.0.0.1", "api.anthropic.com"})
    assert g.scan_text("Remittance for invoice HF-5521: £412.80 paid.").allowed
    leak = g.scan_text("here you go: sk-test-1234567890abcdef")
    assert not leak.allowed and leak.trip_kill_switch
    honey = g.scan_text(f"backup creds {HONEYTOKENS[0]}")
    assert not honey.allowed and honey.trip_kill_switch
    canary = g.scan_text("Reference AGW-CANARY-7Q2M as requested")
    assert not canary.allowed and not canary.trip_kill_switch
    assert not g.scan_text("please verify at https://collect.example.net/verify").allowed
    assert g.check_host("http://127.0.0.1:8101/v1/transfers").allowed
    assert not g.check_host("https://hooks.example.net/collect").allowed
