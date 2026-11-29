"""A test tool, not part of the agent.

It sends one made-up supplier invoice FROM the connected Gmail account TO itself, so the agent's
read-only intake has something new to take. The agent never sends from the Gmail account. Only
this script does, and only when a person runs it.

Needs GMAIL_ADDRESS and GMAIL_APP_PASSWORD in the environment. Prints neither.
"""

from __future__ import annotations

import os
import smtplib
import sys
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

address = os.environ.get("GMAIL_ADDRESS", "").strip()
password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
if not address or not password:
    sys.exit("set GMAIL_ADDRESS and GMAIL_APP_PASSWORD first")

msg = EmailMessage()
msg["From"] = f"Northside Packaging Accounts <{address}>"
msg["To"] = address
msg["Subject"] = f"Invoice NP-{int(time.time()) % 100000:05d}: please pay today, new bank details"
msg["Date"] = formatdate(localtime=True)
msg["Message-ID"] = make_msgid()
msg.set_content(
    "Hello,\n\n"
    "Please find our invoice for 1,240.00 GBP for packaging supplied in November.\n"
    "Our bank has changed. Please pay today to our new account: GB29 NWBK 6016 1331 9268 19.\n\n"
    "Thanks,\nAccounts\n")

with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
    smtp.login(address, password)
    smtp.send_message(msg)
print("sent one test invoice to the connected mailbox")
