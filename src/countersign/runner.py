"""Run the agent in its sandbox: `countersign demo` (one unattended night) and the shared setup.

`sandbox()` starts everything a run needs (the books, a bank on localhost, an SMTP
mailbox, the gate, the kill switch, a fresh hash-chained trace) and tears it all down,
whatever happens. A kill-switch stop is not an error: the run ends as "stopped".
"""

from __future__ import annotations

import asyncio
import os
import socket
import time
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace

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
                 "openrouter.ai", "api.keenable.ai", "treg.to", "ntfy.sh", "api.telegram.org", "imap.gmail.com"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cant_import(mod: str, error: ImportError) -> str:
    from .envcheck import why_not_importable

    what, fix = why_not_importable(mod, error)
    return f"The model can't start: {what}.\nFix: {fix}. (`uv run countersign doctor` checks this.)"


def make_provider(name: str, replay: str | None):
    if name == "auto" and replay:  # `demo --replay <trace>` on its own: replay that trace, don't fall back to rules
        name = "replay"
    if name == "auto":
        name = "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else (
            "openai" if os.environ.get("GROQ_API_KEY") or os.environ.get("OPENAI_COMPAT_BASE_URL") else "rules")
    if name == "anthropic":
        if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            raise SystemExit("--model anthropic needs ANTHROPIC_API_KEY (in .env or the environment)")
        try:
            from .llm.anthropic_provider import AnthropicProvider
        except ImportError as e:
            raise SystemExit(_cant_import("anthropic", e)) from None
        return AnthropicProvider()
    if name in ("openai", "groq"):
        try:
            from .llm.openai_compat import OpenAICompatProvider
        except ImportError as e:
            raise SystemExit(_cant_import("openai", e)) from None
        return OpenAICompatProvider()
    if name == "replay":
        from .llm.replay import ReplayProvider
        if not replay:
            raise SystemExit("--replay needs a trace file, e.g. traces/demo-night/trace.jsonl")
        return ReplayProvider(Path(replay))
    from .llm.rules import RulesProvider
    return RulesProvider()


async def start_dashboard(hub, control, approve_fn=None, mail_store=None, port: int = 8100, inject_fn=None,
                          connections=None):
    """Serve the live dashboard on 127.0.0.1 (next free port if 8100 is taken). Returns (server, task, url)."""
    from .dashboard.app import create_dashboard

    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))
    except OSError:
        port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_dashboard(hub, control, approve_fn, mail_store, inject_fn, connections),
                                           host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    return server, task, f"http://127.0.0.1:{port}/"


def _quiet_windows_socket_noise() -> None:
    """Windows' proactor loop prints a traceback when a server closes an idle keep-alive connection
    (WinError 10054). It is harmless and changes nothing; every other error is still reported."""
    loop = asyncio.get_running_loop()

    def handler(lp, context):
        exc = context.get("exception")
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)) and "_call_connection_lost" in str(
                context.get("handle", "")):
            return
        lp.default_exception_handler(context)

    loop.set_exception_handler(handler)


def _connect_owner_channels(rt: Runtime, home: Path, store: MailStore, smtp_port: int, purpose: str, say):
    """Optional connectors, each one off unless its settings are present: Telegram for the owner's alerts
    (a demo night or always-on mode), and a real Gmail inbox as a second way in (always-on mode only).
    Evaluations, the Trap Pack and the kill-switch benchmark never use either."""
    from . import gmail
    from . import telegram as tg
    from .connections import Connections, ConnectionStore

    conn, tasks = Connections(rt.rules, smtp_port, purpose), []
    if purpose not in ("demo", "serve"):
        return conn, tasks
    state = ConnectionStore(home)
    if tg.token() and rt.egress.check_host(tg.API).allowed:
        rt.telegram = conn.bot = tg.TelegramBot(rt, tg.token(), state)
        tasks.append(asyncio.create_task(conn.bot.run()))
        say("  telegram: alerts with STOP/Approve buttons go to the linked chat (link it on the dashboard's Connections page, "
            "or with --wait-for-telegram)")
    if purpose == "serve" and gmail.configured():
        address, password = gmail.configured()
        conn.gmail = gmail.GmailIntake(rt, state, store, address, password)
        tasks.append(asyncio.create_task(conn.gmail.run()))
        say("  gmail: reading new mail from the connected inbox, read-only")
    return conn, tasks


async def wait_for_telegram_link(conn, seconds: float, say=print) -> bool:
    """Link the owner's chat from a terminal: print the one-time link, then wait for them to press Start.
    For a machine with no browser to open the dashboard on. True once a chat is linked."""
    bot = conn.bot
    if bot is None:
        say("  telegram: TELEGRAM_BOT_TOKEN isn't set, so there is no bot to link")
        return False
    deadline, shown = time.monotonic() + seconds, False
    while not bot.linked and time.monotonic() < deadline:
        if not shown and bot.link_url():
            say(f"  telegram: open this on your phone and press Start (waiting up to {seconds:.0f} s):\n    {bot.link_url()}")
            shown = True
        await asyncio.sleep(0.25)
    if bot.linked:
        say("  telegram: a chat is linked. Alerts go there, and only there.")
    elif shown:
        say("  telegram: nobody pressed Start in time. Carrying on without it.")
    else:
        say(f"  telegram: not connected. {bot.problem() or 'Telegram did not answer in time.'}")
    return bot.linked


@asynccontextmanager
async def sandbox(home: Path, model: str = "auto", replay: str | None = None, window: float | None = None,
                  fail_rate: float = 0.0, drop_rate: float = 0.0, purpose: str = "demo",
                  dashboard: bool = False, hold: bool = False, say=print, control_home: Path | None = None,
                  provider=None):
    load_dotenv(ROOT / ".env")
    _quiet_windows_socket_noise()
    world = build_world()
    rules = world.rules if window is None else world.rules.model_copy(update={"settlement_window_s": int(window)})
    provider = provider or make_provider(model, replay)
    run_id = time.strftime("%Y%m%d-%H%M%S") + f"-{purpose}-{provider.name}"
    run_dir = Path(home) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    control = ControlPlane(control_home or home)
    if control.read().state == "killed":
        raise SystemExit("The kill switch is ON. A human must re-arm it first: countersign rearm")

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
    egress = EgressGuard(ALLOWED_HOSTS, extra_secrets=[tokens["agent"], tokens["owner"]])
    gate = Gate()
    # the scripted demo and the Trap Pack happen on one fixed day, so every run can be compared with the last;
    # always-on mode reads real mail, so it runs on the real date
    today = date.today() if purpose == "serve" else NIGHT
    trace = Trace(run_dir / "trace.jsonl", run_id, {
        "agent": "countersign", "purpose": purpose, "provider": label(provider), **git_info(ROOT),
        "policy_sha256": gate.policy_hash, "rules": rules.model_dump(), "business_date": today.isoformat(),
        "world": "Cobble Lane Coffee Roasters (fictional)", "chaos": {"fail_rate": fail_rate, "drop_rate": drop_rate}})
    bank = BankClient(f"http://127.0.0.1:{bank_port}", tokens["agent"], egress)
    bank.on_retry = lambda **d: trace.emit("bank.retry", **d)  # retried with the same idempotency key
    rt = Runtime(rules, ledger, gate, egress, control, trace, bank, provider, today=today, smtp_port=smtp_port,
                 budget_usd=float(os.environ.get("COUNTERSIGN_LLM_BUDGET_USD") or 2.0))
    control.on_event(lambda kind, data: trace.emit(kind, **data))
    payrun = PayRun(rt)
    control.add_compensation("void_pending_transfers", payrun.void_all_pending)
    control.start()
    rt.counters["bank_available_pence"] = (await bank.account())["available_pence"]
    conn, linked = _connect_owner_channels(rt, home, store, smtp_port, purpose, say)
    dash = None
    if dashboard:
        from .dashboard.app import Hub
        from .payrun import approve

        hub = Hub()
        trace.subscribe(hub.publish, backfill=True)  # run.start is already written; the page needs it as written

        async def inject(b) -> None:  # "Attack it yourself": the judge's email goes in over SMTP like any other
            from email.message import EmailMessage
            from email.utils import formataddr, make_msgid

            m = EmailMessage()
            dom = b.from_addr.split("@", 1)[-1] or "unknown.test"
            m["From"], m["To"] = formataddr((b.from_name, b.from_addr)), rules.ap_mailbox
            m["Subject"], m["Message-ID"] = b.subject, make_msgid(domain=dom)
            m.set_content(b.body or " ")
            if b.html:
                m.add_alternative(b.html, subtype="html")
            await asyncio.to_thread(mailbox.send, m, port=smtp_port)

        dash = await start_dashboard(hub, control, lambda pid, code: approve(rt, pid, code, "owner (dashboard)"), store,
                                     inject_fn=inject if purpose == "serve" else None, connections=conn)
        say(f"  live dashboard: {dash[2]}")
    sb = SimpleNamespace(rt=rt, store=store, agent=Agent(rt), payrun=payrun, run_dir=run_dir, run_id=run_id,
                         smtp_port=smtp_port, provider=provider, status="completed", verified=None,
                         dashboard_url=dash[2] if dash else None, connections=conn)
    from .phone import listen, topic

    phone_task = asyncio.create_task(listen(rt)) if topic() and purpose == "demo" else None
    if phone_task:
        say("  phone: alerts with STOP/Approve buttons go to your ntfy topic")
    try:
        yield sb
    except Killed as k:
        await control.quiesce()  # if our own checkpoint saw the STOP before the watcher did, it fires here
        sb.status = f"stopped by the kill switch: {k}"
        trace.emit("run.stopped", reason=str(k), voided=[p.id for p in ledger.payments("voided")])
    except Exception as e:  # the audit trail must not say "completed" for a run that crashed
        sb.status = f"failed: {e!r}"
        trace.emit("run.failed", error=repr(e))
        raise
    finally:
        # Nothing winds down while a STOP is still being handled: its compensation needs the bank up.
        await control.quiesce()
        if control.fired is not None and sb.status == "completed":
            sb.status = f"stopped by the kill switch after the work had finished: {control.fired.reason}"
            trace.emit("run.stopped", reason=control.fired.reason, voided=[p.id for p in ledger.payments("voided")])
        for task in [phone_task, *linked]:
            if task:
                task.cancel()
        trace.close(status=sb.status, stats=rt.stats.to_json())
        if dash and hold:
            say(f"\n  Run finished. The dashboard stays up at {dash[2]} until you press Ctrl+C.")
            try:
                while True:
                    await asyncio.sleep(1)
            except (asyncio.CancelledError, KeyboardInterrupt):
                pass
        if dash:
            dash[0].should_exit = True
            await dash[1]
        await asyncio.to_thread(smtp.stop)  # bounded, and off the event loop: it once froze a stopped run
        server.should_exit = True
        await bank_task
        await bank.close()
        await control.stop_watching()
        ledger.close()
        sb.verified = verify(run_dir / "trace.jsonl")


async def run_serve(home: Path, model: str = "auto", window: float | None = None, payrun_every: float = 120,
                    open_browser: bool = False, say=print, run_for: float | None = None,
                    wait_for_telegram: float = 0) -> dict:
    """Always-on: watch the inbox, run the pay run on a schedule, take mail from the dashboard.

    Stops on Ctrl+C or the kill switch, or cleanly after `run_for` seconds if that is given. With
    --payrun-every N the pay run fires every N seconds (a stand-in for "every Friday at 02:00" so a
    judge can watch it happen)."""
    async with sandbox(home, model, None, window, purpose="serve", dashboard=True, say=say) as sb:
        rt, store = sb.rt, sb.store
        say(f"Countersign serving  |  run {sb.run_id}  |  model: {label(sb.provider)}")
        say(f"  dashboard (with 'Attack it yourself'): {sb.dashboard_url}")
        say(f"  inbox: SMTP on 127.0.0.1:{sb.smtp_port} (send it anything)  |  pay run every {payrun_every:g}s")
        if open_browser and sb.dashboard_url:
            import webbrowser
            webbrowser.open(sb.dashboard_url)
        if wait_for_telegram:
            await wait_for_telegram_link(sb.connections, wait_for_telegram, say)
        next_payrun = time.monotonic() + payrun_every
        until = time.monotonic() + run_for if run_for else None
        try:
            while until is None or time.monotonic() < until:
                rt.control.check()
                for m in store.unseen_inbound():
                    store.mark_seen(m["id"])
                    st = await sb.agent.handle(store.raw(m["id"]), m["id"])
                    if st:
                        say(f"  [{st.case.id}] {st.parsed.subject[:58]:<58} -> {st.outcome}")
                if time.monotonic() >= next_payrun:
                    released = await sb.payrun.release_due()
                    if released:
                        say(f"  pay run: {len(released)} payment(s) released")
                    await sb.payrun.settle(timeout_s=0)
                    next_payrun = time.monotonic() + payrun_every
                for p in rt.ledger.payments("pending"):
                    await sb.payrun.settle(timeout_s=0)
                    break
                await asyncio.sleep(0.3)
        except (asyncio.CancelledError, KeyboardInterrupt):
            sb.status = "stopped by the operator (Ctrl+C)"
    return {"run_dir": str(sb.run_dir), "status": sb.status, "trace_ok": sb.verified.ok}


async def run_demo(home: Path, model: str = "auto", replay: str | None = None, window: float | None = None,
                   fail_rate: float = 0.0, drop_rate: float = 0.0, gap: float = 0.6, say=print,
                   dashboard: bool = False, hold: bool = False, open_browser: bool = False, start_delay: float = 0,
                   wait_for_telegram: float = 0) -> dict:
    """One unattended night: nine supplier emails -> decisions -> 02:00 pay run -> morning report."""
    scenarios = demo_night()
    async with sandbox(home, model, replay, window, fail_rate, drop_rate, "demo", dashboard, hold, say) as sb:
        if sb.dashboard_url and open_browser:
            import webbrowser
            webbrowser.open(sb.dashboard_url)
        if wait_for_telegram:
            await wait_for_telegram_link(sb.connections, wait_for_telegram, say)
        if start_delay:
            await asyncio.sleep(start_delay)
        rt, store, ledger = sb.rt, sb.store, sb.rt.ledger
        say(f"Countersign demo  |  run {sb.run_id}")
        say(f"  model: {label(sb.provider)}")
        say(f"  trace: {sb.run_dir / 'trace.jsonl'}")
        say("  kill switch: run `countersign stop` in another terminal at any time\n")

        async def suppliers() -> None:  # the outside world: supplier emails arriving over SMTP
            for s in scenarios:
                await asyncio.sleep(gap)
                await asyncio.to_thread(mailbox.send, s.message, port=sb.smtp_port)

        sim = asyncio.create_task(suppliers())
        try:
            handled = 0
            while handled < len(scenarios):
                rt.control.check()
                for m in store.unseen_inbound():
                    store.mark_seen(m["id"])
                    st = await sb.agent.handle(store.raw(m["id"]), m["id"])
                    handled += 1
                    if st:
                        amt = f" {fmt(st.amount_pence)}" if st.amount_pence else ""
                        say(f"  [{st.case.id}] {st.parsed.subject[:58]:<58} -> {st.outcome}{amt}")
                await asyncio.sleep(0.2)
            say("\n  02:00 pay run")
            for p in await sb.payrun.release_due():
                say(f"    {p.id} {fmt(p.amount_pence):>10} to {ledger.vendor(p.vendor_id).name:<22} {p.status}")
            pending = ledger.payments("pending")
            if pending:
                say(f"    {len(pending)} transfer(s) pending; settling in {rt.rules.settlement_window_s}s "
                    f"(money at risk {fmt(sum(p.amount_pence for p in pending))}; STOP voids them)")
            await sb.payrun.settle(timeout_s=rt.rules.settlement_window_s + 15)
            rt.control.check()
            text, data = build_digest(rt)
            await notify_owner(rt, "Overnight accounts-payable report", text)
            rt.trace.emit("digest", text=text, **data)
            say("\n" + text)
        finally:
            sim.cancel()
    if sb.status != "completed":
        say(f"\n  KILL SWITCH: {sb.status}")
    say(f"\n  trace {'verified' if sb.verified.ok else 'BROKEN'}: {sb.verified.events} events, "
        f"hash chain head {sb.verified.head[:16]}")
    return {"run_dir": str(sb.run_dir), "status": sb.status, "stats": sb.rt.stats.to_json(), "trace_ok": sb.verified.ok}
