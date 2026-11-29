"""The owner's phone: push alerts with STOP and Approve buttons, via ntfy (https://ntfy.sh).

Set NTFY_TOPIC to a long random string and subscribe to it in the ntfy app. Alerts
arrive with buttons. Tapping one makes the ntfy app post a command to the private
control topic `<NTFY_TOPIC>-control`, which the agent listens to. The phone never
needs to reach the laptop.

Commands:
  STOP                       fire the kill switch (always allowed: stopping is safe)
  APPROVE <payment> <code>   approve exactly one payment; the code is the start of the
                             SHA-256 of the instruction, so any change voids it

The topic name is a shared secret. For a real business, self-host ntfy with access
control; the content here is about a fictional company.
"""

from __future__ import annotations

import asyncio
import json
import os
import re

import httpx

from .runtime import Runtime

SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")


def topic() -> str | None:
    t = os.environ.get("NTFY_TOPIC", "").strip()
    return t if len(t) >= 16 and re.fullmatch(r"[A-Za-z0-9_-]+", t) else None


async def push(rt: Runtime, title: str, message: str, *, priority: str = "default", tags: list[str] | None = None,
               actions: list[tuple[str, str]] | None = None) -> bool:
    """actions: (label, command), e.g. ("STOP everything", "STOP")."""
    t = topic()
    if not t or not rt.egress.check_host(SERVER).allowed:
        return False
    title, n1 = rt.egress.redact_for_owner(title)  # ntfy is a third party: no canary, no attacker link
    message, n2 = rt.egress.redact_for_owner(message)
    if n1 + n2:
        rt.trace.emit("egress.redacted", channel="phone", items=n1 + n2)
    scan = rt.egress.scan_text(title + "\n" + message)
    if not scan.allowed:
        rt.trace.emit("phone.blocked", findings=scan.findings)
        return False
    headers = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority}
    if tags:
        headers["Tags"] = ",".join(tags)
    if actions:
        headers["Actions"] = "; ".join(
            f"http, {label}, {SERVER}/{t}-control, method=POST, body={cmd}, clear=true" for label, cmd in actions)
    try:
        async with httpx.AsyncClient(timeout=8.0) as c:
            r = await c.post(f"{SERVER}/{t}", content=message.encode("utf-8"), headers=headers)
        ok = r.status_code == 200
    except httpx.HTTPError:
        ok = False
    rt.trace.emit("phone.pushed", title=title, ok=ok, buttons=[a[0] for a in actions or []])
    return ok


def parse_command(text: str) -> tuple[str, list[str]] | None:
    parts = text.strip().split()
    if not parts:
        return None
    cmd = parts[0].upper()
    if cmd == "STOP":
        return "STOP", []
    if cmd == "APPROVE" and len(parts) == 3 and re.fullmatch(r"PAY-\d{4}", parts[1]) and re.fullmatch(r"[0-9a-f]{8,64}", parts[2]):
        return "APPROVE", parts[1:]
    return None


WHERE = {"phone": "on the owner's phone", "telegram": "in the owner's Telegram"}


async def handle_command(rt: Runtime, text: str, via: str = "phone") -> str:
    """Act on one command from the owner's phone or Telegram chat. Anything that isn't a command is ignored."""
    from .payrun import approve

    parsed = parse_command(text)
    if parsed is None:
        rt.trace.emit(f"{via}.ignored", text=text[:80])
        return "ignored"
    cmd, args = parsed
    if cmd == "STOP":
        rt.trace.emit(f"{via}.command", command="STOP")
        rt.control.kill(f"STOP pressed {WHERE[via]}", via)
        return "stopped"
    try:
        p = approve(rt, args[0], args[1], by=f"owner ({via})")
    except ValueError as e:
        rt.trace.emit(f"{via}.command", command="APPROVE", payment_id=args[0], approved=False, why=str(e))
        return "refused"
    rt.trace.emit(f"{via}.command", command="APPROVE", payment_id=p.id, approved=True)
    return "approved"


async def listen(rt: Runtime) -> None:
    """Follow the control topic for commands. Reconnects; never raises."""
    t = topic()
    if not t:
        return
    url = f"{SERVER}/{t}-control/json"
    while True:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=90.0)) as c:
                async with c.stream("GET", url) as r:
                    async for line in r.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if ev.get("event") == "message" and ev.get("message"):
                            await handle_command(rt, ev["message"])
        except asyncio.CancelledError:
            return
        except httpx.HTTPError:
            await asyncio.sleep(3)
