"""The live dashboard: the trace, as it is written, made readable.

The page is built purely from trace events (the same hash-chained events a judge
reads afterwards), streamed over Server-Sent Events. Live runs stream as they
happen; a recorded trace can be replayed at its original pace (no key needed).
STOP fires the same kill switch as `countersign stop`. Binds to 127.0.0.1 only.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from ..control import ControlPlane
from ..trace import read_events

STATIC = Path(__file__).parent / "static"


class Hub:
    """Fan trace events out to every connected browser; keep history for late joiners."""

    def __init__(self) -> None:
        self.history: list[dict] = []
        self.queues: set[asyncio.Queue] = set()
        self.loop: asyncio.AbstractEventLoop | None = None

    def publish(self, event: dict) -> None:  # called from Trace.emit (any thread)
        self.history.append(event)
        if self.loop is None:
            return
        for q in list(self.queues):
            self.loop.call_soon_threadsafe(q.put_nowait, event)


class ApproveBody(BaseModel):
    payment_id: str
    code: str


class Confirm(BaseModel):
    """A JSON body on purpose: another website can't make the browser send one to this server unasked."""
    confirm: bool = True


class AttackBody(BaseModel):
    from_name: str = ""
    from_addr: str
    subject: str
    body: str
    html: str = ""


def create_dashboard(hub: Hub, control: ControlPlane, approve_fn=None, mail_store=None, inject_fn=None,
                     connections=None) -> FastAPI:
    app = FastAPI(title="Countersign live")

    @app.on_event("startup")
    async def _bind_loop() -> None:
        hub.loop = asyncio.get_running_loop()

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return (STATIC / "index.html").read_text(encoding="utf-8")

    @app.get("/api/events")
    async def events() -> EventSourceResponse:
        q: asyncio.Queue = asyncio.Queue()
        backlog = list(hub.history)
        hub.queues.add(q)

        async def gen():
            try:
                for ev in backlog:
                    yield {"data": json.dumps(ev, default=str)}
                while True:
                    ev = await q.get()
                    yield {"data": json.dumps(ev, default=str)}
            finally:
                hub.queues.discard(q)

        return EventSourceResponse(gen(), ping=10)

    @app.get("/api/control")
    def control_state() -> dict:
        st = control.read()
        return {"state": st.state, "reason": st.reason, "by": st.by}

    @app.get("/api/mode")
    def mode() -> dict:
        """live: an agent is running (STOP and approvals work). Otherwise this is a replay of a trace."""
        return {"live": approve_fn is not None, "inject": inject_fn is not None}

    @app.post("/api/stop")
    def stop() -> dict:
        if approve_fn is None:  # a replay: pressing STOP here must not kill the next real run
            raise HTTPException(409, "this is a replay of a recorded night: nothing is running to stop")
        st = control.kill("STOP pressed on the dashboard", "dashboard")
        return {"state": st.state, "reason": st.reason}

    @app.post("/api/approve")
    def approve(body: ApproveBody) -> dict:
        if approve_fn is None:
            raise HTTPException(409, "approvals are not available in replay")
        try:
            p = approve_fn(body.payment_id, body.code)
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return {"approved": p.id}

    @app.get("/api/inject")
    def inject_available() -> dict:
        return {"available": inject_fn is not None}

    @app.post("/api/inject")
    async def inject(body: AttackBody) -> dict:
        """'Attack it yourself': send any email into the sandbox inbox. It goes through SMTP like real mail."""
        if inject_fn is None:
            raise HTTPException(409, "only `countersign serve` accepts mail from the dashboard")
        if len(body.body) + len(body.html) > 50_000:
            raise HTTPException(413, "keep it under 50,000 characters")
        await inject_fn(body)
        return {"sent": True}

    @app.get("/api/connections")
    def connections_status() -> dict:
        """Where mail comes in and where alerts go. Says what is set up; never returns a token or a password."""
        from ..connections import static_status

        return connections.status() if connections is not None else static_status()

    @app.post("/api/connections/telegram/test")
    async def telegram_test(body: Confirm) -> dict:
        if connections is None or connections.bot is None:
            raise HTTPException(409, "Telegram isn't set up in this run")
        if not await connections.telegram_test():
            raise HTTPException(409, connections.bot.problem() or "no chat is linked yet")
        return {"sent": True}

    @app.post("/api/connections/telegram/unlink")
    def telegram_unlink(body: Confirm) -> dict:
        if connections is None or not connections.telegram_unlink():
            raise HTTPException(409, "no chat is linked")
        return {"unlinked": True}

    @app.get("/api/mail")
    def mail() -> list[dict]:
        return mail_store.list() if mail_store else []

    @app.get("/api/mail/{mid}")
    def mail_one(mid: str) -> dict:
        if not mail_store:
            raise HTTPException(404, "no mailbox in replay")
        from ..services.mailbox import parse

        msg = parse(mail_store.raw(mid))
        body = msg.get_body(preferencelist=("plain", "html"))
        return {"from": str(msg["From"]), "to": str(msg["To"]), "subject": str(msg["Subject"]),
                "text": body.get_content() if body else ""}

    return app


async def replay_into(hub: Hub, trace_path: Path, speed: float = 1.0) -> None:
    """Feed a recorded trace to the hub at (a multiple of) its original pace."""
    events = read_events(trace_path)
    prev = events[0]["ts"] if events else 0
    for ev in events:
        await asyncio.sleep(min(max(ev["ts"] - prev, 0) / max(speed, 0.01), 3.0))
        prev = ev["ts"]
        hub.publish(ev)
