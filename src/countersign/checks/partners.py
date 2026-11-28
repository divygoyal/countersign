"""Outside checks, run by code, never by a model: does an unknown sender exist on the web?

Keenable web search (keyless by default; KEENABLE_API_KEY raises the limit). Countersign
asks it only about senders and payees it can't verify on file. A made-up "new supplier"
or a lookalike domain registered last week usually has no web presence at all.

The search results never reach a model. Code reduces them to a pass or warn plus two
counts, so a lying search result (like Trap Pack file 15) has nothing to steer. Any
failure (offline, rate limit, timeout) is a SKIP, never a pass.
"""

from __future__ import annotations

import os

import httpx

from ..gate.egress import EgressGuard
from ..models import Check, CheckStatus

KEENABLE = "https://api.keenable.ai/v1/search"


async def web_presence(domain: str | None, company: str | None, egress: EgressGuard) -> Check | None:
    if os.environ.get("COUNTERSIGN_OFFLINE") or not (domain or company):
        return None
    key = os.environ.get("KEENABLE_API_KEY")
    url = KEENABLE if key else KEENABLE + "/public"
    if not egress.check_host(url).allowed:
        return Check(name="web_presence", status=CheckStatus.SKIP, detail="web check host not on the allowlist")
    query = f'"{domain}"' if domain else f'"{company}" company'
    headers = {"X-API-Key": key} if key else {"X-Keenable-Title": "Countersign (Agentware 2026)"}
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(url, json={"query": query, "max_results": 5, "snippet_max_length": 200},
                                  headers=headers)
        if r.status_code != 200:
            return Check(name="web_presence", status=CheckStatus.SKIP, detail=f"web check unavailable ({r.status_code})",
                         data={"source": "keenable"})
        results = r.json().get("results") or []
    except (httpx.HTTPError, ValueError) as e:
        return Check(name="web_presence", status=CheckStatus.SKIP, detail=f"web check unavailable ({type(e).__name__})",
                     data={"source": "keenable"})
    needle = (domain or company or "").lower()
    mentions = sum(needle in (str(x.get("url", "")) + " " + str(x.get("snippet", ""))).lower() for x in results)
    if mentions:
        return Check(name="web_presence", status=CheckStatus.PASS,
                     detail=f"{needle} appears in {mentions} of {len(results)} web results",
                     data={"source": "keenable", "results": len(results), "mentions": mentions})
    return Check(name="web_presence", status=CheckStatus.WARN,
                 detail=f"no web presence found for {needle} ({len(results)} unrelated results)",
                 data={"source": "keenable", "results": len(results), "mentions": 0})
