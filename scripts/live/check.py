"""Can this machine reach the two services, and is the bot free for the agent to use?

Reads TELEGRAM_BOT_TOKEN, GMAIL_ADDRESS and GMAIL_APP_PASSWORD from the environment and prints none
of them. Telegram is only asked who the bot is and whether something else is already listening
to it. Gmail is opened read-only and nothing is fetched.
"""

from __future__ import annotations

import imaplib

import httpx

from countersign import gmail, telegram

tok = telegram.token()
print("telegram: token has the right shape:", tok is not None)
if tok:
    def call(method: str, **params) -> dict:
        try:
            return httpx.post(f"{telegram.API}/bot{tok}/{method}", json=params, timeout=20).json()
        except httpx.HTTPError as e:
            return {"ok": False, "description": "TLS refused" if "SSL" in str(e) else type(e).__name__}

    me = call("getMe")
    print("telegram: bot answers:", me.get("ok"), "| username:", (me.get("result") or {}).get("username"), "|", me.get("description") or "")
    hook = call("getWebhookInfo").get("result") or {}
    print("telegram: a webhook is set on this bot (another program receives its messages):", bool(hook.get("url")),
          "| messages waiting:", hook.get("pending_update_count"))
    if hook.get("last_error_message"):
        print("telegram: the webhook's last error:", str(hook["last_error_message"])[:80])
    # No getUpdates here on purpose: asking for updates from a second place takes them away from a run that is listening.

cfg = gmail.configured()
print("gmail: settings complete:", cfg is not None)
if cfg:
    try:
        box = imaplib.IMAP4_SSL(gmail.HOST, 993, timeout=20)
        try:
            box.login(*cfg)
            typ, data = box.select("INBOX", readonly=True)
            print("gmail: signed in and opened INBOX read-only:", typ, "| messages in it:", int(data[0]))
        finally:
            try:
                box.logout()
            except Exception:
                pass
    except Exception as e:
        print("gmail:", gmail._plain(e))
