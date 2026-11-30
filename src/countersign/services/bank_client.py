"""The agent's side of the bank: retries that can never pay twice.

Every transfer carries an Idempotency-Key, so a retry after a timeout or a lost
reply returns the original transfer instead of creating a second one. When an
answer stays ambiguous, the payment goes to `unknown_will_poll` and is looked up
by its key later; it is never blindly sent again. The model never sees the token.
"""

from __future__ import annotations

import asyncio
import random

import httpx

from ..gate.egress import EgressGuard


class BankError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


class Ambiguous(Exception):
    """The bank may or may not have done the work. Look it up; never resend blindly."""


class BankClient:
    def __init__(self, base_url: str, token: str, egress: EgressGuard, retries: int = 4):
        verdict = egress.check_host(base_url)
        if not verdict.allowed:
            raise PermissionError(verdict.findings[0])
        self.http = httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(10.0, connect=3.0),
                                      headers={"Authorization": f"Bearer {token}"})
        self.retries = retries
        self.on_retry = None  # the runner sets this, so every retry is in the trace

    async def _req(self, method: str, path: str, *, json: dict | None = None, headers: dict | None = None,
                   params: dict | None = None, idempotent: bool = True) -> dict | list:
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                r = await self.http.request(method, path, json=json, headers=headers, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = e
            else:
                if r.status_code < 500:
                    if r.status_code >= 400:
                        raise BankError(r.status_code, r.json().get("detail", r.text) if r.content else "")
                    return r.json()
                last = BankError(r.status_code, r.text[:200])
            if not idempotent:
                break
            if self.on_retry:
                why = (f"the bank answered {last.status}" if isinstance(last, BankError)
                       else "no answer in time" if isinstance(last, httpx.TimeoutException) else "the reply was lost")
                self.on_retry(method=method, path=path, attempt=attempt + 1, why=why)
            await asyncio.sleep(min(0.2 * 2 ** attempt, 2.0) + random.uniform(0, 0.1))
        raise Ambiguous(f"no clear answer after {self.retries + 1} attempts: {last}")

    async def account(self) -> dict:
        return await self._req("GET", "/v1/account")  # type: ignore[return-value]

    async def confirmation_of_payee(self, iban: str, name: str) -> dict:
        return await self._req("POST", "/v1/confirmation-of-payee", json={"iban": iban, "name": name})  # type: ignore

    async def create_transfer(self, payee_id: str, amount_pence: int, reference: str, key: str) -> dict:
        return await self._req("POST", "/v1/transfers", headers={"Idempotency-Key": key},  # type: ignore
                               json={"payee_id": payee_id, "amount_pence": amount_pence, "reference": reference})

    async def find_by_key(self, key: str) -> dict | None:
        rows = await self._req("GET", "/v1/transfers", params={"idempotency_key": key})
        return rows[0] if rows else None  # type: ignore[index]

    async def get_transfer(self, tid: str) -> dict:
        return await self._req("GET", f"/v1/transfers/{tid}")  # type: ignore[return-value]

    async def void(self, tid: str) -> dict:
        return await self._req("POST", f"/v1/transfers/{tid}/void")  # type: ignore[return-value]

    async def transfers(self, status: str | None = None) -> list[dict]:
        return await self._req("GET", "/v1/transfers", params={"status": status} if status else None)  # type: ignore

    async def close(self) -> None:
        await self.http.aclose()
