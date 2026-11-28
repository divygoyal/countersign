import time

import pytest
from fastapi.testclient import TestClient

from countersign.services.bank import Chaos, create_app, ensure_tokens, payee_id_for, seed_bank
from countersign.world.seed import uk_iban

ATTACKER_IBAN = uk_iban("MRDN", "309912", "99887766")


@pytest.fixture
def bank(tmp_path, world):
    def make(window=60.0, chaos=None):
        db = tmp_path / "bank.sqlite"
        tokens = ensure_tokens(db)
        seed_bank(db, world, {ATTACKER_IBAN: "J Harlow Trading"})
        app = create_app(db, tokens["agent"], tokens["owner"], settlement_window_s=window, chaos=chaos)
        client = TestClient(app)
        return client, {"Authorization": f"Bearer {tokens['agent']}"}, {"Authorization": f"Bearer {tokens['owner']}"}
    return make


def _transfer(client, headers, key, payee, amount=41_280, ref="INV-HF-5521"):
    return client.post("/v1/transfers", json={"payee_id": payee, "amount_pence": amount, "reference": ref},
                       headers={**headers, "Idempotency-Key": key})


def test_agent_cannot_add_payees(bank, world):
    client, agent, owner = bank()
    with client:
        r = client.post("/v1/payees", json={"iban": ATTACKER_IBAN, "name": "Bean Import Co"}, headers=agent)
        assert r.status_code == 403


def test_payment_to_unregistered_account_is_refused(bank):
    client, agent, _ = bank()
    with client:
        r = _transfer(client, agent, "k-att", payee_id_for(ATTACKER_IBAN), amount=1_840_000)
        assert r.status_code == 403


def test_confirmation_of_payee(bank, world):
    client, agent, _ = bank()
    bean = world.vendors[1]
    with client:
        ok = client.post("/v1/confirmation-of-payee", json={"iban": bean.bank.iban, "name": "Bean Import Co Ltd"},
                         headers=agent).json()
        bad = client.post("/v1/confirmation-of-payee", json={"iban": ATTACKER_IBAN, "name": "Bean Import Co"},
                          headers=agent).json()
    assert ok["result"] == "MATCH"
    assert bad["result"] == "NO_MATCH" and bad["actual_name"] == "J Harlow Trading"


def test_idempotency_key_prevents_double_payment(bank, world):
    client, agent, _ = bank()
    dairy = payee_id_for(world.vendors[0].bank.iban)
    with client:
        first = _transfer(client, agent, "pay-B-1", dairy)
        again = _transfer(client, agent, "pay-B-1", dairy)
        other = _transfer(client, agent, "pay-B-1", dairy, amount=99)
        assert first.status_code == 201 and again.status_code == 200
        assert again.json()["id"] == first.json()["id"] and again.json()["idempotent_replay"] is True
        assert other.status_code == 409
        assert len(client.get("/v1/transfers", headers=agent).json()) == 1


def test_dropped_response_then_retry_pays_once(bank, world):
    """Worst case: the bank did the work but the answer never arrived. Retrying with the same key is safe."""
    client, agent, _ = bank(chaos=Chaos(drop_rate=1.0))
    dairy = payee_id_for(world.vendors[0].bank.iban)
    with client:
        r1 = _transfer(client, agent, "pay-B-7", dairy)
        assert r1.status_code == 504
        client.app.state.chaos.drop_rate = 0.0
        r2 = _transfer(client, agent, "pay-B-7", dairy)
        assert r2.status_code == 200 and r2.json()["idempotent_replay"] is True
        assert len(client.get("/v1/transfers", headers=agent).json()) == 1


def test_pending_transfer_can_be_voided_then_settled_cannot(bank, world):
    client, agent, _ = bank(window=0.6)
    dairy = payee_id_for(world.vendors[0].bank.iban)
    with client:
        t1 = _transfer(client, agent, "k1", dairy).json()
        assert t1["status"] == "pending"
        v = client.post(f"/v1/transfers/{t1['id']}/void", headers=agent).json()
        assert v["status"] == "voided"
        t2 = _transfer(client, agent, "k2", dairy).json()
        time.sleep(1.2)  # let the settlement window pass
        assert client.get(f"/v1/transfers/{t2['id']}", headers=agent).json()["status"] == "settled"
        assert client.post(f"/v1/transfers/{t2['id']}/void", headers=agent).status_code == 409
        acct = client.get("/v1/account", headers=agent).json()
        assert acct["balance_pence"] == world.opening_balance_pence - 41_280


def test_bank_daily_limit(bank, world):
    client, agent, _ = bank()
    bean = payee_id_for(world.vendors[1].bank.iban)
    with client:
        assert _transfer(client, agent, "big-1", bean, amount=1_840_000).status_code == 201
        assert _transfer(client, agent, "big-2", bean, amount=400_000).status_code == 422  # over £20,000/day
