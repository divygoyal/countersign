# AGENT.md: how Countersign works

**Track:** Open Track (back-office work). **Job:** a small business's accounts payable, unattended.
**Models:** Claude Opus 5.5 (`claude-opus-5-5`) as Reader and Clerk through the official Anthropic SDK, with server-side refusal fallbacks. An OpenAI-compatible open model (Groq) is used for the model-swap test. A rules-only mode needs no model. **Stack:** Python 3.11+, FastAPI and Uvicorn, SQLite, aiosmtpd, Cedar (cedarpy), pdfplumber and pypdf, reportlab, schwifty, Beautiful Soup, ftfy, httpx, pydantic, pytest and hypothesis.

## Why this job

Accounts payable is a clerk's job that small businesses hand over today. It is also where business email compromise (BEC) does its damage. The classic attack is a supplier's "our bank details have changed" email, often sent from a lookalike domain and attached to a perfectly real invoice copied from a hijacked thread:
- UK Finance ([*Annual Fraud Report 2026*, p.41](https://www.ukfinance.org.uk/system/files/2026-06/UK%20Finance%20Fraud%20Report%202026.pdf)): invoice and mandate fraud cost **£41.3m** in 2025. **68%** of that was on business accounts, and only **48%** was returned.
- FBI IC3 ([via Nacha](https://www.nacha.org/news/fbis-ic3-finds-almost-85-billion-lost-business-email-compromise-last-three-years)): US BEC losses were **$2.77bn** in 2024.

A clerk under pressure ("CEO here, urgent") bends rules. Code doesn't. And the most dangerous field in the whole job, *which bank account*, is one Countersign's model is never allowed to write.

## The design in one rule

> **Untrusted text can never choose where money goes, who receives a message, or how much is paid.**

Three mechanisms enforce it:
1. **Reader/Clerk split** (Meta's "Agents Rule of Two"). The **Reader** is a model that reads untrusted text and has **no tools**. The **Clerk** is a model with tools that **never sees raw text**, only a case file built by code. Neither component combines untrusted input with the power to act.
2. **Typed trust** ([`trust.py`](src/countersign/trust.py)).
   - The payee account, every email recipient and every amount ceiling are `Trusted` values.
   - Only the ledger can mint a `Trusted` value, from the owner's records.
   - A test fails the build if any other module even mentions the mint key.
   - `schedule_payment` takes only a case ID.
3. **The gate** ([`gate/gate.py`](src/countersign/gate/gate.py), [`policy/countersign.cedar`](policy/countersign.cedar)). Every proposed action is decided in code before it runs: **ALLOW**, **NEEDS_APPROVAL** or **DENY**, and a refusal lists every rule that fired.

## One case, step by step

| Step | Code | What happens |
|---|---|---|
| 1. Trigger | `services/mailbox.py` | A real SMTP server on localhost receives the email; the agent polls for unseen mail. The 02:00 pay run is the second trigger. |
| 2. X-ray | `reader/xray.py`, `reader/parse.py` | Every part (plain text, HTML, PDF, CSV, ICS) is split into **visible** text and **hidden** text: white or 1-pt text, `display:none`, off-screen CSS, comments, alt text, base64 attributes, zero-width and Unicode-tag smuggling, PDF render mode 3. Hidden text is kept as evidence and never reaches a model. Headers (sender domain, Reply-To, SPF/DKIM/DMARC) are parsed by code. |
| 3. Reader | `clerk/prompts.py` (`READER_SYSTEM`, `READER_SCHEMA`) | A model with **no tools** transcribes the visible text into a fixed JSON form using structured outputs: category, pressure signals, and invoice fields **exactly as printed**. It does no arithmetic and corrects nothing. The message sits between random boundary tokens and is labelled as data. Every field is length-capped. |
| 4. Checks | `checks/core.py` | Deterministic code checks: sender versus the vendor master (lookalikes by confusables, edit distance, brand-plus-words; impersonation of our own domain); Reply-To; email auth; arithmetic (lines, subtotal, VAT, total); impossible dates; printed bank details versus the vendor master; duplicates (exact and fuzzy); three-way match against the order and the goods receipt (1% tolerance); contract ranges for bills with no order; early-payment discount terms. |
| 5. Books | `agent.py`, `services/ledger.py` | Every invoice from a verified supplier is entered, including held ones, so a re-sent copy is caught. The schema itself makes a second entry of the same invoice, or a second payment for a bill, impossible. |
| 6. Clerk | `agent.py`, `clerk/tools.py` | A model with tools gets the code-built case file: IDs, flags, check results, the vendor record and the owner's limits. The few values copied from the message (sender domain, invoice number, check details) pass the outbound content scan first, so the Clerk can't repeat a canary or a link. It proposes one action at a time. |
| 7. Gate | `gate/gate.py` | Invariants first (kill switch, a `Trusted` payee, amount within the order or contract), then the Cedar policies. A DENY goes back to the Clerk with every rule. |
| 8. Act | `clerk/tools.py`, `notify.py`, `planner.py` | Schedule on the payment calendar, email a template to the contact **on file**, freeze a supplier, hold, alert the owner. |
| 9. Pay run | `payrun.py` | Nothing is released for a bill on hold. Release-time gate re-check, then Confirmation of Payee, then idempotent **pending** transfers, then settlement, then remittance. An ambiguous bank answer is looked up by key and never re-sent blindly. |
| 10. Report | `digest.py` | The morning report: paid, scheduled, waiting, stopped and why, discounts taken, model cost, proposals refused. |

Anything unclear goes to the same safe default: a model error, a refusal, a Clerk that doesn't finish within 10 turns, or an exception. The default is **hold and tell the owner**, and nothing is paid.

## The Clerk's tools and their permissions

| Tool | What the model chooses | What code decides | Gate rules |
|---|---|---|---|
| `schedule_payment(case_id)` | Which case | Payee (vendor master), amount (invoice total, at most the order's or contract's remainder, minus any discount), pay date (planner) | K0, P1–P8, D1–D4, A1 (autopay), A2 (owner approval), T1–T3 |
| `request_correction(case_id, issues[])` | Issue codes from a fixed list | Recipient (contact on file), wording (template) | E0, A4, plus the egress scan |
| `start_bank_change_verification(case_id)` | Which case | Which supplier to freeze (verified or claimed), the template to the contact on file, the owner alert | A3, E0, A4 |
| `hold_case(case_id, reason)` / `escalate_to_owner(case_id, reason)` | A reason from a fixed list | Recipient (owner from the rulebook). A hold cancels any payment already scheduled for the bill ([`holds.py`](src/countersign/holds.py)). | A3, E0 |
| `mark_duplicate` / `file_document(case_id, category)` | A category from a fixed list | | A3 |
| `list_open_orders(vendor_id)` / `match_order(case_id, po_id)` | A PO id | Refused unless the bill names that order in its visible text; then the three-way match re-runs in code | no money moves |
| `close_case(case_id, outcome, note)` | Outcome and a one-line note | The note is scanned; if it fails, it is withheld | |

The pay run's `release_transfer` is decided by R1–R3 and A5: the payee is still the vendor master's, the supplier is not frozen, and the amount is at most the bill.

**Two calls out besides the model.** When a sender or payee isn't on file, code asks Keenable's web search whether the domain exists anywhere on the web, and Treg's company lookup whether a real company stands behind it ([`checks/partners.py`](src/countersign/checks/partners.py)). Only the domain is sent (or, with no domain, the company name); Keenable needs no key and Treg needs `TREG_TOKEN`; each answer becomes a pass or a warning in code and never reaches a model; a failure is a skip, never a pass. `COUNTERSIGN_OFFLINE=1` turns both off, and the tests always do.

## The owner's rulebook ([`policy/rules.toml`](policy/rules.toml))

The rulebook sets:
- the pay day (Friday);
- pay on the due date, not before, unless a discount is offered;
- a cash floor of $5,000;
- a daily cap of $10,000;
- a per-payment limit of $2,500 for autopay;
- a 1% matching tolerance;
- a settlement window during which STOP voids.

Each supplier also has a mode (`autopay` or `ask`) and its own limit. The first payment to any payee always waits for a person (rule D4).

## Models and providers ([`llm/`](src/countersign/llm/))

| Provider | Reader | Clerk | Notes |
|---|---|---|---|
| `anthropic` | `claude-opus-5-5`, effort `low`, structured JSON output | `claude-opus-5-5`, effort `medium`, strict tools | Server-side refusal fallbacks (`fallbacks: "default"`); the system prompt and tools are cached; costs are metered per call |
| `openai` | any OpenAI-compatible model (default on Groq: `openai/gpt-oss-120b`) | same | used for the model-swap test |
| `rules` | scripted transcriptions of the nine demo emails (a test double) | a fixed decision table | no model; labelled as such in every trace |
| `replay` | answers recorded in a trace | same | no key; everything else runs live |

## How it was built

The 72 hours began on 27 Nov at 18:00 UTC. The first day went on research and the plan, which stay outside the repo. The code was written from 28 Nov, 15:41 UTC, with Claude Code: every commit names it as co-author. The first hour of commits is large because Claude Code wrote the planned modules one after another; from then on, work was committed as it was done. Nothing in the repo predates kickoff.

## The trace (audit trail)

Every step writes one JSON line in `.countersign/runs/<run>/trace.jsonl`:
- `message.received`, `xray.hidden`, `llm.read`;
- `checks`, `clerk.case_file`, `llm.turn`, `clerk.proposed`;
- `gate.verdict`, `tool.result`, `email.sent`/`email.blocked`, `vendor.frozen`;
- `payment.*`, `bank.confirmation_of_payee`;
- `kill.*`, `digest`.

Each line carries the SHA-256 of the line before it. `run.start` records the git commit, the dirty flag, the provider and the policy hash. Model calls are recorded with their usage and cost; that is what makes `replay` possible.
