"""`countersign demo`: one unattended night, trigger to result.

Starts the sandbox (bank on localhost, SMTP mailbox, the books), lets nine supplier
emails land over real SMTP, and the agent works every one on its own: X-ray,
Reader, checks, Clerk, gate, action. Then the pay run releases what is due, the
transfers settle, remittances go out, and the owner gets the morning report.
The kill switch works throughout (`countersign stop` from another terminal).
"""

from __future__ import annotations

import asyncio
import os
import socket
import time
from datetime import date
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from .agent import Agent
from .control import ControlPlane, Killed
from .digest import build_digest
from .gate.egress import EgressGuard
from .gate.gate import Gate
from .llm.base import label
from .money import fmt
from .notify import notify_owner
from .payrun import PayRun
from .runtime import Runtime
from .services import mailbox
from .services.bank import Chaos, create_app, ensure_tokens, seed_bank
from .services.bank_client import BankClient
from .services.ledger import Ledger
from .services.mailbox import MailStore, SandboxSMTP
from .trace import Trace, git_info, verify
from .world.scenarios import ATTACKER_ACCOUNTS, NIGHT, demo_night
from .world.seed import ROOT, build_world

ALLOWED_HOSTS = {"127.0.0.1", "localhost", "api.anthropic.com", "api.groq.com", "integrate.api.nvidia.com",
                 "openrouter.ai", "api.keenable.ai", "treg.to", "ntfy.sh"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_provider(name: str, replay: str | None):
    if name == "auto":
        name = "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else (
            "openai" if os.environ.get("GROQ_API_KEY") or os.environ.get("OPENAI_COMPAT_BASE_URL") else "rules")
    if name == "anthropic":
        from .llm.anthropic_provider import AnthropicProvider
        return AnthropicProvider()
    if name in ("openai", "groq"):
        from .llm.openai_compat import OpenAICompatProvider
        return OpenAICompatProvider()
    if name == "replay":
        from .llm.replay import ReplayProvider
        if not replay:
            raise SystemExit("--replay needs a trace file, e.g. traces/demo-night-claude/trace.jsonl")
        return ReplayProvider(Path(replay))
    from .llm.rules import RulesProvider
    return RulesProvider()


async def run_demo(home: Path, model: str = "auto", replay: str | None = None, window: float | None = None,
                   fail_rate: float = 0.0, drop_rate: float = 0.0, gap: float = 0.6, say=print) -> dict:
    load_dotenv(ROOT / ".env")
    world = build_world()
    rules = world.rules if window is None else world.rules.model_copy(update={"settlement_window_s": int(window)})
    provider = make_provider(model, replay)
    run_id = time.strftime("%Y%m%d-%H%M%S") + f"-{provider.name}"
    run_dir = home / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    ledger = Ledger(run_dir / "books.sqlite", rules)
    ledger.seed(world)
    bank_db = run_dir / "bank.sqlite"
    tokens = ensure_tokens(bank_db)
    seed_bank(bank_db, world, ATTACKER_ACCOUNTS)
    bank_port, smtp_port = free_port(), free_port()
    app = create_app(bank_db, tokens["agent"], tokens["owner"], rules.settlement_window_s,
                     chaos=Chaos(fail_rate=fail_rate, drop_rate=drop_rate))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=bank_port, log_level="warning"))
    bank_task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    store = MailStore(run_dir / "mail.sqlite", rules.ap_mailbox)
    smtp = SandboxSMTP(store, port=smtp_port)
    smtp.start()

    control = ControlPlane(home)
    if control.read().state == "killed":
        raise SystemExit("The kill switch is ON. A human must re-arm it first: countersign rearm")
    egress = EgressGuard(ALLOWED_HOSTS, extra_secrets=[tokens["agent"], tokens["owner"]])
    gate = Gate()
    trace = Trace(run_dir / "trace.jsonl", run_id, {
        "agent": "countersign", "provider": label(provider), **git_info(ROOT), "policy_sha256": gate.policy_hash,
        "rules": rules.model_dump(), "business_date": NIGHT.isoformat(), "world": "Cobble Lane Coffee Roasters (fictional)",
        "chaos": {"fail_rate": fail_rate, "drop_rate": drop_rate}})
    bank = BankClient(f"http://127.0.0.1:{bank_port}", tokens["agent"], egress)
    rt = Runtime(rules, ledger, gate, egress, control, trace, bank, provider, today=NIGHT, smtp_port=smtp_port,
                 budget_usd=float(os.environ.get("COUNTERSIGN_LLM_BUDGET_USD") or 2.0))
    control.on_event(lambda kind, data: trace.emit(kind, **data))
    payrun = PayRun(rt)
    control.add_compensation("void_pending_transfers", payrun.void_all_pending)
    control.start()
    rt.counters["bank_available_pence"] = (await bank.account())["available_pence"]
    agent = Agent(rt)
    scenarios = demo_night()
    say(f"Countersign demo night  |  run {run_id}")
    say(f"  model: {label(provider)}")
    say(f"  trace: {run_dir / 'trace.jsonl'}")
    say(f"  kill switch: run `countersign stop` in another terminal at any time\n")

    async def suppliers() -> None:  # the outside world: supplier emails arriving over SMTP
        for s in scenarios:
            await asyncio.sleep(gap)
            await asyncio.to_thread(mailbox.send, s.message, port=smtp_port)

    sim = asyncio.create_task(suppliers())
    status, handled = "completed", 0
    try:
        while handled < len(scenarios):
            control.check()
            for m in store.unseen_inbound():
                store.mark_seen(m["id"])
                st = await agent.handle(store.raw(m["id"]), m["id"])
                handled += 1
                if st:
                    amt = f" {fmt(st.amount_pence)}" if st.amount_pence else ""
                    say(f"  [{st.case.id}] {st.parsed.subject[:58]:<58} -> {st.outcome}{amt}")
            await asyncio.sleep(0.2)
        say("\n  02:00 pay run")
        for p in await payrun.release_due():
            say(f"    {p.id} {fmt(p.amount_pence):>10} to {ledger.vendor(p.vendor_id).name:<22} {p.status}")
        pending = ledger.payments("pending")
        if pending:
            say(f"    {len(pending)} transfer(s) pending; settling in {rules.settlement_window_s}s "
                f"(money at risk {fmt(sum(p.amount_pence for p in pending))}; STOP voids them)")
        await payrun.settle(timeout_s=rules.settlement_window_s + 15)
        control.check()
        text, data = build_digest(rt)
        await notify_owner(rt, "Overnight accounts-payable report", text)
        trace.emit("digest", text=text, **data)
        say("\n" + text)
    except Killed as k:
        await control.quiesce()
        status = f"stopped by the kill switch: {k}"
        trace.emit("run.stopped", reason=str(k), voided=[p.id for p in ledger.payments("voided")])
        say(f"\n  KILL SWITCH: {k}. Voided: {', '.join(p.id for p in ledger.payments('voided')) or 'nothing pending'}")
    finally:
        sim.cancel()
        trace.close(status=status, stats=rt.stats.to_json())
        smtp.stop()
        server.should_exit = True
        await bank_task
        await bank.close()
        await control.stop_watching()
        ledger.close()
    v = verify(run_dir / "trace.jsonl")
    say(f"\n  trace {'verified' if v.ok else 'BROKEN'}: {v.events} events, hash chain head {v.head[:16]}")
    return {"run_dir": str(run_dir), "status": status, "stats": rt.stats.to_json(), "trace_ok": v.ok}
