"""Outside checks, run by code, never by a model: does an unknown sender exist on the web,
and does a real company stand behind its domain?

Keenable web search (keyless by default; KEENABLE_API_KEY raises the limit). Countersign
asks it only about senders and payees it can't verify on file. A made-up "new supplier"
or a lookalike domain registered last week usually has no web presence at all.

Treg's routed company lookup (treg.companies.enrich, through TREG_TOKEN) is asked about the
same senders: is there a company record for the domain? A look-alike domain registered for
a scam usually has none. Only the domain is sent (the company name on the bill only when
there is no domain), with a cost ceiling Treg enforces on every call.

Neither answer reaches a model as it came. Code reduces each to a pass or warn plus a few
facts: counts for the web search; for the company lookup, the company's name cut to 60
plain characters, its domain, founding year and size. A lying search result (like Trap
Pack file 15) has nothing to steer; a lying company record has at most those 60
characters. Any failure (offline, no key, rate limit, timeout, out of credit) is a SKIP or
no check at all, never a pass. Neither check decides anything on its own: each is one more
line the Clerk and the owner see.
"""

from __future__ import annotations

import os
import re
from urllib.parse import urlparse

import httpx

from ..gate.egress import EgressGuard
from ..models import Check, CheckStatus

KEENABLE = "https://api.keenable.ai/v1/search"
TREG = "https://treg.to/call/treg.companies.enrich"
TREG_MAX_COST_USD = "0.01"  # sent as X-Treg-Route-Max-Cost: Treg refuses a dearer lookup (402, unbilled)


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


_HOST = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
_NOT_PLAIN = re.compile(r"[^\w .,&'()-]+")
_CODE = re.compile(r"^[a-z0-9_.-]{1,60}$")


def _host(value: object) -> str | None:
    """A domain (or a website's full address) as a plain lowercase host name, an international one
    in its xn-- form. None when it isn't one."""
    if not isinstance(value, str) or not value.strip():
        return None
    v = value.strip().lower()
    try:
        if "://" in v:
            v = urlparse(v).hostname or ""
        v = v.rstrip(".").removeprefix("www.").encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        return None
    return v if _HOST.match(v) else None


def _plain(value: object, n: int = 60) -> str | None:
    """Outside text kept as a short plain phrase: letters, digits, spaces and . , & ' ( ) - only."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return None
    return " ".join(_NOT_PLAIN.sub(" ", value).split())[:n].strip() or None


def _int(value: object) -> int | None:
    try:
        return int(value) if not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _treg(status: CheckStatus, detail: str, **data) -> Check:
    return Check(name="company_record", status=status, detail=detail,
                 data={"source": "treg", **{k: v for k, v in data.items() if v is not None}})


async def company_record(domain: str | None, company: str | None, egress: EgressGuard) -> Check | None:
    """Is there a company record for the sender's domain (or, with no domain, the company name)?

    None when the check is off: COUNTERSIGN_OFFLINE, no TREG_TOKEN, or nothing to ask about.
    PASS: a record for this domain, with the company's name. WARN: no record, or the nearest
    record uses another domain. SKIP: anything that went wrong; nothing is ever passed by default.
    """
    token = os.environ.get("TREG_TOKEN", "").strip()
    if os.environ.get("COUNTERSIGN_OFFLINE") or not token or not (domain or company):
        return None
    host = _host(domain) if domain else None
    if domain and not host:
        return _treg(CheckStatus.SKIP, "company lookup skipped: the sender's domain is not a plain domain name")
    query = {"domain": host} if host else {"name": _plain(company, 80)}
    if not all(query.values()):
        return _treg(CheckStatus.SKIP, "company lookup skipped: no plain company name to look up")
    if not egress.check_host(TREG).allowed:
        return _treg(CheckStatus.SKIP, "company lookup host not on the allowlist")
    if not egress.scan_text(next(iter(query.values())), allow_urls=True).allowed:
        return _treg(CheckStatus.SKIP, "company lookup not sent: the value failed the content scan")
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(TREG, json=query,
                                  headers={"X-Treg-Token": token, "X-Treg-Route-Max-Cost": TREG_MAX_COST_USD})
    except httpx.HTTPError as e:
        return _treg(CheckStatus.SKIP, f"company lookup unavailable ({type(e).__name__})")
    cost = _int(r.headers.get("X-Treg-Cost-Micro"))  # what Treg charged, in millionths of a dollar
    if token in r.text:
        return _treg(CheckStatus.SKIP, "company lookup answer withheld: it repeated a secret", cost_micro=cost)
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code != 200:  # 202 (still running), 402 (out of credit, over the ceiling), 403, 429, 5xx ...
        code = body.get("error") if isinstance(body, dict) else None
        why = f" {code}" if isinstance(code, str) and _CODE.match(code) else ""
        return _treg(CheckStatus.SKIP, f"company lookup unavailable ({r.status_code}{why})", cost_micro=cost)
    if not isinstance(body, dict) or "output" not in body or not isinstance(body["output"], dict | None):
        return _treg(CheckStatus.SKIP, "company lookup unavailable (unexpected answer)", cost_micro=cost)
    out = body["output"] or {}
    meta = body.get("_treg") if isinstance(body.get("_treg"), dict) else {}
    served = r.headers.get("X-Treg-Served-By") or meta.get("served_by")
    facts = {"looked_up": "domain" if host else "name", "cost_micro": cost,
             "served_by": served if isinstance(served, str) and _CODE.match(served) else None}
    needle = host or f'"{query["name"]}"'
    firm = _plain(out.get("name"))
    if not firm:  # Treg's contract for this tool: a miss is a 200 whose output has no name
        incomplete = meta.get("incomplete") is True or r.headers.get("X-Treg-Route-Incomplete", "").lower() == "true"
        return _treg(CheckStatus.WARN, f"no company record found for {needle}"
                     + (" (some sources did not answer)" if incomplete else ""),
                     found=False, incomplete=incomplete, **facts)
    record = _host(out.get("domain")) or _host(out.get("website"))
    founded = _int(out.get("founded"))
    founded = founded if founded and 1600 <= founded <= 2100 else None
    size = _plain(out.get("employees"), 20)
    facts |= {"found": True, "company": firm, "record_domain": record, "founded": founded, "employees": size}
    if host and record and not (host == record or host.endswith("." + record) or record.endswith("." + host)):
        return _treg(CheckStatus.WARN, f"no company record for {host}; the nearest match, {firm}, uses {record}",
                     **facts)
    extra = ", ".join(x for x in (founded and f"founded {founded}", size and f"headcount {size}") if x)
    return _treg(CheckStatus.PASS, f"company record found for {needle}: {firm}" + (f" ({extra})" if extra else ""),
                 **facts)
