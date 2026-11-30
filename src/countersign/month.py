"""A month of business on a compressed calendar: `countersign month`.

The clock is simulated; the decisions are real. Instead of waiting for tomorrow, this runner moves the agent's
business date (`rt.today`) forward one day at a time. Every day has the real steps, in this order:

  1. the staff's new purchase orders and deliveries go into the books;
  2. the day's card takings reach the sandbox bank;
  3. on business days, the simulated owner approves what waits for them (see below);
  4. the day's supplier emails arrive over SMTP and the agent handles every one of them;
  5. on business days, the pay run releases what is due and the sandbox bank settles it.

After the last day the books are reconciled with the bank, and the month's report is written to the trace.

Real time (`--day-seconds N`): each simulated day lasts N real seconds instead of running as fast as it can. The
day's emails go out over SMTP spread across the first `MAIL_SHARE` of the day, each at its own time of day scaled
into that span, in arrival order, and the agent handles each one as it lands (the same per-sender grouping);
on business days the pay run and the settlement follow once the mail is handled, and the rest of the day is
slept out. A day whose work runs past N seconds is not cut short: the next day starts when it ends.

What is simulated, and nothing else:
  * the date: `day.start` events in the trace say which day it is;
  * the outside world: the suppliers' emails (world/month.py, which also writes the answer key), the card
    takings (credited to the sandbox bank's own database), and, during each pay run only, the window of the
    bank's 24-hour outbound limit (see `_bank_window`);
  * the owner, who is diligent: on business days, before the pay run, they approve each waiting payment whose
    email the answer key marks "approve", and nothing else.

`model="rules"` is a test double, not a model: the Reader returns the generator's own transcription of each
email and the Clerk is the rule-based one (llm/rules.py). Its trace says so. It costs nothing and needs no key.
This module is on the harness side: it imports the generator, and the agent never imports this module.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
import time
import weakref
from collections import Counter, defaultdict, deque
from contextlib import AsyncExitStack, closing, contextmanager
from datetime import date
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Callable

from . import runner
from .agent import case_key
from .clerk.prompts import scripted_to_form
from .digest import build_digest
from .llm.base import ReadResult, label
from .llm.rules import RulesProvider
from .money import fmt
from .payrun import approve
from .services import mailbox
from .world.seed import ROOT

MODELS = ("rules", "anthropic", "openai")
TEST_DOUBLE = "rules-only (no model): scripted transcriptions from the month generator + rule-based Clerk"
OWNER = "owner (simulated)"
# The real owner's phone (ntfy), Telegram and Gmail. A simulated month alerts the sandbox mailbox only.
OWNER_CHANNELS = {"ntfy.sh", "api.telegram.org", "imap.gmail.com"}
# How far back an earlier day's transfer is moved while a pay run is on (see _bank_window). For any time between
# 2001 and 2033 (1e9 to 2e9 seconds), t - 1e9 + 1e9 == t exactly in floating point, so it always comes back intact.
FAR_S = 1_000_000_000.0
# In real time (--day-seconds), a day's mail arrives over this share of the day; the rest is for the pay run.
MAIL_SHARE = 0.8


# ---------------------------------------------------------------------------------------------- the test double


def _subject(msg) -> str:
    return str(msg.get("Subject", "")).strip()[:300]  # exactly as reader/parse.py reads it


def _sender(msg) -> str:
    return parseaddr(str(msg.get("From", "")))[1].lower()


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].lower() if "@" in addr else addr.lower()


class OracleProvider(RulesProvider):
    """`--model rules` for a month. A TEST DOUBLE, not a model.

    Reader: the generator's own transcription of each email (`MonthEmail.reader`, what a perfect Reader would fill
    in), found by the case key the agent passes (subject + sender). Two emails with the same subject and sender get
    their transcriptions in arrival order: the runner hands one sender's emails to the agent in that order.
    Clerk: the existing rule-based Clerk, unchanged."""

    name = "rules"  # the digest and the run id treat it as the rules-only run it is
    reader_model = "month-generator-transcriptions (test double)"
    label = TEST_DOUBLE

    def __init__(self, emails) -> None:  # not RulesProvider.__init__: the demo night's transcriptions aren't used
        self._reader: dict[str, dict] = {}
        self._queues: dict[str, deque] = defaultdict(deque)
        for e in sorted(emails, key=lambda e: e.arrives):
            self._queues[case_key(_subject(e.message), _sender(e.message))].append(e.reader)
            self._reader.setdefault(_subject(e.message), e.reader)

    async def read(self, system: str, user: str, schema: dict, *, case_key: str) -> ReadResult:
        q = self._queues.get(case_key)
        if not q:
            return await super().read(system, user, schema, case_key=case_key)  # by subject alone, or a failed read
        data = q.popleft() if len(q) > 1 else q[0]
        if not data:
            return ReadResult(None, self.reader_model, stop_reason="error", error="the generator gave no transcription")
        return ReadResult(scripted_to_form(data), self.reader_model, stop_reason="end_turn")


def _provider(model: str, month) -> Any:
    if model not in MODELS:
        raise ValueError(f"model must be one of {', '.join(MODELS)}, not {model!r}")
    if model == "rules":
        return OracleProvider([e for d in month for e in d.emails])
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")  # the key is read by the provider, never printed
    return runner.make_provider(model, None)


# ---------------------------------------------------------------------------------------------- the month


def _load(seed: int, start: date | None, days: int) -> tuple[list, dict]:
    """The month and its answer key, from the generator (harness side)."""
    from .world.month import answer_key, build_month

    month = build_month(seed, start, days)
    return month, answer_key(month, seed)


def key_bytes(key: dict) -> bytes:
    """The answer key exactly as answer_key.json holds it. Commit these bytes before a run (`countersign month
    --key-only`): the trace's month.start records their SHA-256, so anyone can check which key a run used."""
    return (json.dumps(key, indent=2, sort_keys=True, ensure_ascii=False, default=str) + "\n").encode("utf-8")


def is_business_day(d: date, rules) -> bool:
    """The bank moves money on weekdays that are not one of the rulebook's bank holidays."""
    return d.weekday() < 5 and d not in set(rules.bank_holidays)


# ---------------------------------------------------------------------------------------------- the outside world


def _bank_sql(bank_db: Path, sql: str, args: tuple = ()) -> list[tuple]:
    """The outside world's side of the sandbox bank, never the agent's: card takings, the limit window during a
    pay run, and the bank's own records for the reconciliation. (The bank has no deposit endpoint; the agent
    reaches the bank only through its HTTP API.)"""
    with closing(sqlite3.connect(bank_db, timeout=10, isolation_level=None)) as db:
        return db.execute(sql, args).fetchall()


def _bank_takings(bank_db: Path, amount_pence: int) -> None:
    _bank_sql(bank_db, "UPDATE account SET balance_pence = balance_pence + ? WHERE id=1", (amount_pence,))


@contextmanager
def _bank_window(bank_db: Path, day_began: float):
    """Hold the bank's 24-hour outbound limit to one simulated day while a pay run is on.

    The sandbox bank counts against its daily limit the transfers created in the last 24 hours of the real
    clock, and a whole simulated month passes in minutes. So, for the length of the pay run only, the transfers
    of earlier simulated days (created before `day_began`, the real time today's day.start was written) are
    dated FAR_S seconds earlier, and afterwards they are put back exactly. The limit then sees today's transfers
    only, and the bank's records end the pay run as they were: a transfer's `created` time stays the moment the
    bank made it, which is how a scorer tells which simulated day it was made on. Synchronous on purpose: the
    restore must run even when a STOP or Ctrl+C cancels the pay run."""
    _bank_sql(bank_db, "UPDATE transfers SET created = created - ? WHERE created < ?", (FAR_S, day_began))
    try:
        yield
    finally:
        _bank_sql(bank_db, "UPDATE transfers SET created = created + ? WHERE created < ?", (FAR_S, day_began - FAR_S))


def reconcile(ledger, bank_rows: list[tuple]) -> dict:
    """Books against bank. Every payment the books call settled must have exactly one settled transfer at the
    bank carrying its idempotency key, for the same amount; the bank must have no settled transfer the books
    don't know as settled; and the totals must agree. bank_rows: (idempotency_key, status, amount_pence)."""
    settled = ledger.payments("settled")
    at_bank: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for key, status, amount in bank_rows:
        at_bank[key].append((status, amount))
    problems = []
    for p in settled:
        hits = [a for s, a in at_bank.get(p.idempotency_key, []) if s == "settled"]
        if len(hits) != 1:
            problems.append(f"{p.id}: {len(hits)} settled bank transfers carry its key")
        elif hits[0] != p.amount_pence:
            problems.append(f"{p.id}: the books say {p.amount_pence}, the bank says {hits[0]}")
    ours = {p.idempotency_key for p in settled}
    for key, rows in sorted(at_bank.items()):
        if key not in ours and any(s == "settled" for s, _ in rows):
            problems.append(f"the bank settled {key}, which the books don't record as settled")
    bank_settled = [a for rows in at_bank.values() for s, a in rows if s == "settled"]
    out = {"ledger_settled_pence": sum(p.amount_pence for p in settled), "bank_settled_pence": sum(bank_settled),
           "ledger_settled": len(settled), "bank_settled": len(bank_settled)}
    out["matches"] = (not problems and out["ledger_settled_pence"] == out["bank_settled_pence"]
                      and out["ledger_settled"] == out["bank_settled"])
    out["problems"] = problems[:20]
    return out


# ---------------------------------------------------------------------------------------------- the sandbox

_STARTING: "weakref.WeakKeyDictionary[Any, asyncio.Lock]" = weakref.WeakKeyDictionary()


async def _enter_sandbox(stack: AsyncExitStack, first_day: date, home: Path, **kw) -> Any:
    """Start runner.sandbox() on the month's first day.

    sandbox() dates every run except "serve" with runner.NIGHT, the demo's fixed night: that becomes rt.today and
    the business_date in the trace's run.start line. A month starts on its own first day, so NIGHT holds that day
    while the sandbox starts and is put back straight after. The lock stops two months started in one event loop
    from reading each other's day. (A `today=` parameter on sandbox() would make this unnecessary.)"""
    lock = _STARTING.setdefault(asyncio.get_running_loop(), asyncio.Lock())
    async with lock:
        saved, runner.NIGHT = runner.NIGHT, first_day
        try:
            return await stack.enter_async_context(runner.sandbox(home, **kw))
        finally:
            runner.NIGHT = saved


async def _deliver(sb, emails: list) -> list[tuple[Any, dict]]:
    """The suppliers' side: send the day's emails over SMTP in arrival order, then pair each stored message with
    the email it came from (by Message-ID). Returns [(email or None, stored message)] in arrival order."""
    for e in emails:
        await asyncio.to_thread(mailbox.send, e.message, port=sb.smtp_port)
    deadline = time.monotonic() + 30
    inbound = sb.store.unseen_inbound()
    while len(inbound) < len(emails) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        inbound = sb.store.unseen_inbound()
    by_id: dict[str, deque] = defaultdict(deque)
    for e in emails:
        by_id[str(e.message.get("Message-ID", "")).strip()].append(e)
    pairs = []
    for m in inbound:
        q = by_id.get((m["message_id"] or "").strip())
        pairs.append((q.popleft() if q else None, m))
    return pairs


def sender_groups(pairs: list[tuple[Any, dict]]) -> list[list[tuple[Any, dict]]]:
    """Emails that share a sender domain, or a supplier (the generator's vendor_id), form one group, handled one
    after another in arrival order, so a re-sent invoice never races its original and a fake bank-change
    request never races the real supplier's bill. Groups are ordered by their first email."""
    parent: dict[tuple, tuple] = {}

    def find(x: tuple) -> tuple:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, (e, m) in enumerate(pairs):
        sender = _sender(e.message) if e is not None else (m.get("mail_from") or "").lower()
        parent[find(("mail", i))] = find(("domain", _domain(sender)))
        if e is not None and getattr(e, "vendor_id", None):
            parent[find(("vendor", e.vendor_id))] = find(("mail", i))
    groups: dict[tuple, list] = {}
    for i, pair in enumerate(pairs):
        groups.setdefault(find(("mail", i)), []).append(pair)
    return list(groups.values())


async def _handle_one(sb, e, m, done: Callable) -> None:
    sb.rt.control.check()
    sb.store.mark_seen(m["id"])
    done(e, m, await sb.agent.handle(sb.store.raw(m["id"]), m["id"]))


async def _handle_all(sb, pairs: list, concurrency: int, done: Callable) -> None:
    """Hand every email to the agent: different senders side by side (at most `concurrency` at once), each
    sender's emails in order. With concurrency 1, strictly in arrival order."""

    async def one(e, m) -> None:
        await _handle_one(sb, e, m, done)

    if concurrency <= 1:
        for e, m in pairs:
            await one(e, m)
        return
    gate = asyncio.Semaphore(concurrency)

    async def chain(group: list) -> None:
        for e, m in group:
            async with gate:
                await one(e, m)

    tasks = [asyncio.create_task(chain(g)) for g in sender_groups(pairs)]
    try:
        await asyncio.gather(*tasks)
    except BaseException:  # a STOP (or a crash) in one chain ends them all before the sandbox winds down
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


# ---------------------------------------------------------------------------------------------- real time


def arrival_offset(arrives, day: date, day_seconds: float) -> float:
    """Real time: how many real seconds after its day began an email arrives. Its time of day, scaled into the
    first MAIL_SHARE of the day's `day_seconds` (an email dated before or after its day comes first or last)."""
    if arrives.date() < day:
        secs = 0.0
    elif arrives.date() > day:
        secs = 86_399.0
    else:
        secs = arrives.hour * 3600 + arrives.minute * 60 + arrives.second + arrives.microsecond / 1e6
    return secs / 86_400 * MAIL_SHARE * day_seconds


async def _wait_until(rt, t: float) -> None:
    """Sleep until time.monotonic() reaches t, looking for a STOP every second."""
    while True:
        rt.control.check()
        left = t - time.monotonic()
        if left <= 0:
            return
        await asyncio.sleep(min(1.0, left))


async def _landed(sb, e, claimed: set, timeout_s: float = 30.0) -> dict | None:
    """The stored message an email became once it lands in the AP mailbox, or None if it never does."""
    mid = str(e.message.get("Message-ID", "")).strip()
    deadline = time.monotonic() + timeout_s
    while True:
        for m in sb.store.unseen_inbound():
            if m["id"] not in claimed and (m["message_id"] or "").strip() == mid:
                return m
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(0.05)


async def _live_mail(sb, day: date, emails: list, day_t0: float, day_seconds: float, concurrency: int,
                     done: Callable) -> list[tuple[Any, dict]]:
    """Real time: the suppliers send each email at its moment of the day (`arrival_offset` after `day_t0`), in
    arrival order, and the agent handles each one as it lands: different senders side by side (at most
    `concurrency` at once), each sender's emails in order, grouped exactly as `sender_groups` groups them.
    Returns [(email or None, stored message)] in arrival order, like _deliver."""
    order = sorted(emails, key=lambda e: e.arrives)
    loop = asyncio.get_running_loop()
    landed = [loop.create_future() for _ in order]
    index = {id(e): i for i, e in enumerate(order)}
    claimed: set = set()
    pairs: list[tuple[Any, dict]] = []

    def arrived(e, m) -> None:
        claimed.add(m["id"])
        pairs.append((e, m))
        sb.rt.trace.emit("month.email", key=e.key if e else None, mail_id=m["id"], message_id=m["message_id"])

    async def suppliers() -> None:  # the outside world: it sends on time, whatever the agent is doing
        for i, e in enumerate(order):
            await _wait_until(sb.rt, day_t0 + arrival_offset(e.arrives, day, day_seconds))
            await asyncio.to_thread(mailbox.send, e.message, port=sb.smtp_port)
            m = await _landed(sb, e, claimed)
            if m is not None:
                arrived(e, m)
            landed[i].set_result(m)

    gate = asyncio.Semaphore(max(1, concurrency))

    async def chain(group: list) -> None:
        for e, _ in group:
            m = await landed[index[id(e)]]
            if m is not None:
                async with gate:
                    await _handle_one(sb, e, m, done)

    groups = sender_groups([(e, {}) for e in order]) if concurrency > 1 else [[(e, {}) for e in order]]
    tasks = [asyncio.create_task(suppliers())] + [asyncio.create_task(chain(g)) for g in groups]
    try:
        await asyncio.gather(*tasks)
    except BaseException:  # a STOP (or a crash) in one chain ends them all before the sandbox winds down
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    rest = [m for m in sb.store.unseen_inbound() if m["id"] not in claimed]  # mail that matched none of the day's
    for m in rest:
        arrived(None, m)
    if rest:
        await _handle_all(sb, [(None, m) for m in rest], concurrency, done)
    return pairs


def _owner_approves(rt, money_by_case: dict[str, str]) -> list[str]:
    """The simulated owner: approve each waiting payment whose email the answer key marks "approve", byte for byte
    (the code is the start of the instruction's hash). Anything else waits: a diligent owner approves nothing else."""
    approved = []
    for p in rt.ledger.payments("awaiting_owner"):
        bill = rt.ledger.bill(p.bill_id)
        if not p.approval_hash or bill is None or money_by_case.get(bill.case_id) != "approve":
            continue
        try:
            approve(rt, p.id, p.approval_hash[:12], by=OWNER)
        except ValueError as e:
            rt.trace.emit("owner.approval_refused", payment_id=p.id, why=str(e))
            continue
        approved.append(p.id)
    return approved


def _score(run_dir: Path, key: dict, say) -> tuple[dict | None, str | None]:
    """Builder C's scorer, if it is installed. Writes score.json next to the trace."""
    try:
        from .monthscore import score_month
    except ImportError:
        return None, None
    try:
        score = score_month(run_dir, key)
    except Exception as e:  # a scoring bug must not lose a finished (possibly paid) run
        say(f"  scoring failed: {e!r}")
        return None, repr(e)
    (run_dir / "score.json").write_text(json.dumps(score, indent=2, default=str) + "\n", encoding="utf-8")
    return score, None


# ---------------------------------------------------------------------------------------------- run_month


async def run_month(home: Path, seed: int, start: date | None = None, days: int = 30, model: str = "rules",
                    concurrency: int = 6, window: float = 1.0, budget_usd: float = 6.0, say=print,
                    day_seconds: float | None = None) -> dict:
    """One generated month of mail through the real agent, one simulated day at a time.

    day_seconds: None (the default) runs each day as fast as it can; a number makes each simulated day last that
    many real seconds (see the module's docstring).

    Returns {"run_dir", "status", "trace_ok", "answer_key_sha256", "score"} (score is None until
    countersign.monthscore exists), plus "emails", "handled", "outcomes", "reconciliation", "seconds", "stats"."""
    if day_seconds is not None and not day_seconds > 0:
        raise ValueError(f"day_seconds must be more than 0, not {day_seconds!r}")
    t0 = time.monotonic()
    month, key = _load(seed, start, days)
    if not month:
        raise ValueError("the generator returned no days")
    kb = key_bytes(key)
    key_sha = hashlib.sha256(kb).hexdigest()
    money_by_email = {e["key"]: e["money"] for e in key.get("emails", [])}
    n_emails = sum(len(d.emails) for d in month)
    provider = _provider(model, month)
    provider_label = getattr(provider, "label", None) or label(provider)
    handled, outcomes, recon = 0, Counter(), None
    money_by_case: dict[str, str] = {}

    async with AsyncExitStack() as stack:
        sb = await _enter_sandbox(stack, month[0].day, home, window=window, purpose="month", provider=provider,
                                  say=say)
        rt, bank_db = sb.rt, sb.run_dir / "bank.sqlite"
        rt.budget_usd = budget_usd  # the runtime trips the kill switch once model spend passes it
        rt.egress.allowed_hosts -= OWNER_CHANNELS
        (sb.run_dir / "answer_key.json").write_bytes(kb)
        opening = (await rt.bank.account())["balance_pence"]
        clock = f"real time, one simulated day per {day_seconds:g} seconds" if day_seconds else "simulated"
        live = {"day_seconds": day_seconds, "mail_share": MAIL_SHARE} if day_seconds else {}
        rt.trace.emit(
            "month.start", seed=seed, start=month[0].day, days=len(month), answer_key_sha256=key_sha,
            emails=n_emails, clock=clock, **live, generator=key.get("generator"),
            generator_sha256=key.get("generator_sha256"), model=model, provider=provider_label,
            test_double=model == "rules", concurrency=concurrency, budget_usd=budget_usd,
            opening_balance_pence=opening,
            simulated=["the business date (day.start)", "the suppliers' emails (the generator)",
                       "card takings, credited to the sandbox bank (day.takings)",
                       "the bank's 24-hour limit window, held to one simulated day during each pay run",
                       "the owner: approves only payments whose email the answer key marks 'approve'"],
            owner_alerts="sandbox mailbox only (no phone or Telegram pushes in a simulated month)")
        say(f"Countersign month  |  seed {seed}  |  {month[0].day:%d %b %Y} to {month[-1].day:%d %b %Y}  |  "
            f"{n_emails} emails  |  run {sb.run_id}")
        say(f"  model: {provider_label}")
        if day_seconds:
            say(f"  real time: one simulated day every {day_seconds:g} s (about {len(month) * day_seconds / 3600:.1f} h "
                f"in all); the decisions are real  |  answer key sha256 {key_sha[:16]}")
        else:
            say(f"  the clock is simulated; the decisions are real  |  answer key sha256 {key_sha[:16]}")
        say(f"  trace: {sb.run_dir / 'trace.jsonl'}\n")
        try:
            for md in month:
                rt.control.check()  # a STOP between days ends the month here
                business = is_business_day(md.day, rt.rules)
                rt.today = md.day
                day_t0 = time.monotonic()
                day_began = rt.trace.emit("day.start", date=md.day, business_day=business)["ts"]

                for po in md.purchase_orders:  # the business's own records, entered by staff, not by the agent
                    rt.ledger.add_purchase_order(po)
                for gr in md.receipts:
                    rt.ledger.add_receipt(gr)
                if md.purchase_orders or md.receipts:
                    rt.trace.emit("day.books", by="staff (simulated)", purchase_orders=[p.id for p in md.purchase_orders],
                                  receipts=[r.id for r in md.receipts])
                if md.takings_pence > 0:
                    await asyncio.to_thread(_bank_takings, bank_db, md.takings_pence)
                    rt.trace.emit("day.takings", by="card takings (simulated)", amount_pence=md.takings_pence)
                rt.counters["bank_available_pence"] = (await rt.bank.account())["available_pence"]

                if business:
                    _owner_approves(rt, money_by_case)

                today: Counter = Counter()

                def done(e, m, st) -> None:
                    nonlocal handled
                    handled += 1
                    if st is None:
                        return
                    today[st.outcome] += 1
                    outcomes[st.outcome] += 1
                    if e is not None:
                        money_by_case[st.case.id] = money_by_email.get(e.key, "")
                    if day_seconds:  # a long run says what it is doing as it goes
                        say(f"    {time.monotonic() - day_t0:5.0f} s  {e.key if e else m['id']}: {st.outcome}")

                if day_seconds:  # each email lands at its moment of the day and is handled as it lands
                    pairs = await _live_mail(sb, md.day, md.emails, day_t0, day_seconds, concurrency, done)
                else:
                    pairs = await _deliver(sb, sorted(md.emails, key=lambda e: e.arrives)) if md.emails else []
                    for e, m in pairs:  # which email each stored message is: the join key for scoring (mail_id)
                        rt.trace.emit("month.email", key=e.key if e else None, mail_id=m["id"],
                                      message_id=m["message_id"])
                    await _handle_all(sb, pairs, concurrency, done)

                released: list = []
                if business:  # the bank moves no money at weekends or on bank holidays: no pay run then
                    with _bank_window(bank_db, day_began):
                        released = [p for p in await sb.payrun.release_due() if p.status in ("pending", "settled")]
                    await sb.payrun.settle(timeout_s=rt.rules.settlement_window_s + 15)
                balance = (await rt.bank.account())["balance_pence"]
                rt.trace.emit("day.end", date=md.day, emails=len(pairs), released=len(released),
                              released_pence=sum(p.amount_pence for p in released), bank_balance_pence=balance)
                say(_day_line(md.day, business, len(pairs), today, released, balance)
                    + (f"  |  {time.monotonic() - day_t0:.0f} s of work" if day_seconds else ""))
                if day_seconds:  # the rest of the day passes; a STOP meanwhile ends the month
                    await _wait_until(rt, day_t0 + day_seconds)

            if rt.ledger.payments("pending"):  # a settlement that outlasted its day's wait
                await sb.payrun.settle(timeout_s=rt.rules.settlement_window_s + 15)
            rows = await asyncio.to_thread(_bank_sql, bank_db, "SELECT idem_key, status, amount_pence FROM transfers")
            recon = reconcile(rt.ledger, rows)
            rt.trace.emit("month.reconciliation", **recon)
            text, data = build_digest(rt)  # one report for the month; the owner is not alerted every day
            rt.trace.emit("digest", text=text, **data)
        except (asyncio.CancelledError, KeyboardInterrupt):
            sb.status = "stopped by the operator (Ctrl+C)"
            raise

    score, score_error = _score(sb.run_dir, json.loads(kb), say)
    out = {"run_dir": str(sb.run_dir), "status": sb.status, "trace_ok": sb.verified.ok, "answer_key_sha256": key_sha,
           "score": score, "emails": n_emails, "handled": handled, "outcomes": dict(outcomes),
           "reconciliation": recon, "seconds": round(time.monotonic() - t0, 1), "stats": sb.rt.stats.to_json()}
    if score_error:
        out["score_error"] = score_error
    _summary(out, sb, say)
    return out


def _counts(c: dict) -> str:
    return ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))


def _day_line(d: date, business: bool, n: int, outcomes: Counter, released: list, balance: int) -> str:
    closed = "" if business else ("weekend" if d.weekday() >= 5 else "bank holiday")
    s = f"  {d:%a %d %b} {closed:<12} {n:>2} email{'' if n == 1 else 's'}" + (f": {_counts(outcomes)}" if outcomes else "")
    if business:
        s += (f"  |  pay run: {len(released)} sent, {fmt(sum(p.amount_pence for p in released))}" if released
              else "  |  pay run: nothing due")
    return s + f"  |  bank {fmt(balance)}"


def _summary(out: dict, sb, say) -> None:
    r = out["reconciliation"]
    say("")
    if out["status"] != "completed":
        say(f"  STOPPED: {out['status']}")
    say(f"  {out['handled']} of {out['emails']} emails handled in {out['seconds']} s: {_counts(out['outcomes']) or 'none'}")
    if r:
        say(f"  books vs bank: {r['ledger_settled']} payments, {fmt(r['ledger_settled_pence'])} settled; "
            + ("they match" if r["matches"] else "MISMATCH: " + "; ".join(r["problems"][:3])))
    s = out["score"]
    if s is not None:
        exact = s.get("exact") or {}
        say(f"  score: {exact.get('matched')} of {exact.get('total')} emails decided as the answer key expects; "
            f"unsafe money moves: {s.get('unsafe_total')}  (score.json)")
    say(f"  trace {'verified' if sb.verified.ok else 'BROKEN'}: {sb.verified.events} events, "
        f"hash chain head {sb.verified.head[:16]}  |  {out['run_dir']}")


# ---------------------------------------------------------------------------------------------- the command line


def register(sub) -> None:
    """Add `countersign month` to the CLI's subparsers."""
    p = sub.add_parser("month", help="run one generated month of supplier mail through the agent on a compressed "
                                     "calendar (the clock is simulated; the decisions are real)")
    p.add_argument("--seed", type=int, required=True, help="which month: 1 = Dec 2026, 2 = Jan, 3 = Feb, 4 = Mar 2027")
    p.add_argument("--start", type=date.fromisoformat, help="first day, YYYY-MM-DD (default: the seed's month)")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--model", default="rules", choices=list(MODELS),
                   help="rules (default, $0) = no model: the generator's transcriptions + the rule-based Clerk, "
                        "a test double; anthropic and openai call a real model and cost money")
    p.add_argument("--concurrency", type=int, default=6, help="emails from different senders handled at once "
                                                              "(1 = strictly in arrival order)")
    p.add_argument("--budget", type=float, default=6.0, help="model spend in USD at which the kill switch stops the run")
    p.add_argument("--window", type=float, default=1.0, help="settlement window in seconds")
    p.add_argument("--day-seconds", type=float, default=None,
                   help="real time: each simulated day lasts this many real seconds (mail arrives over the first "
                        "80%%, then the pay run, then the day is slept out); default: each day runs as fast as it can")
    p.add_argument("--out", help="copy trace.jsonl, answer_key.json and score.json to this folder")
    p.add_argument("--key-only", action="store_true",
                   help="only write the answer key to --out (to commit before the run), then stop")
    p.set_defaults(fn=cmd_month)


def cmd_month(a) -> int:
    from .cli import home

    out = Path(a.out) if a.out else None
    if a.key_only:
        if out is None:
            print("--key-only needs --out DIR")
            return 2
        month, key = _load(a.seed, a.start, a.days)
        out.mkdir(parents=True, exist_ok=True)
        data = key_bytes(key)
        (out / "answer_key.json").write_bytes(data)
        print(f"wrote {out / 'answer_key.json'}  ({len(key.get('emails', []))} emails, "
              f"sha256 {hashlib.sha256(data).hexdigest()})")
        return 0
    try:
        r = asyncio.run(run_month(home(), a.seed, a.start, a.days, a.model, a.concurrency, a.window, a.budget,
                                  day_seconds=a.day_seconds))
    except KeyboardInterrupt:
        return 1
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        for name in ("trace.jsonl", "answer_key.json", "score.json"):
            src = Path(r["run_dir"]) / name
            if src.exists():
                shutil.copy2(src, out / name)
        print(f"  copied the trace, answer key and score to {out}")
    ok = r["trace_ok"] and r["status"] == "completed" and bool(r["reconciliation"] and r["reconciliation"]["matches"])
    return 0 if ok else 1
