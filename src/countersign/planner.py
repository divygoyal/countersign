"""The payment calendar: WHEN each bill is paid, under the owner's rules.

  * Pay on the last pay day on or before the due date: money stays in the account longest.
  * Exception: if the supplier offers an early-payment discount and the owner allows it,
    pay on the last pay day that still earns the discount.
  * A bill already due (or due before the next pay day) goes in tonight's run.
Every decision carries a plain-English reason that ends up in the trace and the digest.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .models import OwnerRules
from .money import fmt

WEEKDAY = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4}


def last_pay_day_on_or_before(d: date, pay_day: str) -> date:
    return d - timedelta(days=(d.weekday() - WEEKDAY[pay_day]) % 7)


def next_pay_day_on_or_after(d: date, pay_day: str) -> date:
    return d + timedelta(days=(WEEKDAY[pay_day] - d.weekday()) % 7)


@dataclass
class PaymentPlan:
    pay_on: date
    amount_pence: int
    discount_pence: int
    why: str


def plan_payment(gross_pence: int, due: date, discount: tuple[int, date] | None, today: date,
                 rules: OwnerRules) -> PaymentPlan:
    if discount and rules.take_early_discounts:
        bp, by = discount
        when = last_pay_day_on_or_before(by, rules.pay_day)
        if when >= today:
            saved = (gross_pence * bp + 5_000) // 10_000
            return PaymentPlan(when, gross_pence - saved, saved,
                               f"paying on {when:%a %d %b} to take the {bp / 100:g}% early-payment discount "
                               f"(saves {fmt(saved)}; offer ends {by:%d %b})")
    when = last_pay_day_on_or_before(due, rules.pay_day) if rules.pay_on_due_date else next_pay_day_on_or_after(
        today, rules.pay_day)
    if when <= today:
        return PaymentPlan(today, gross_pence, 0, f"due {due:%a %d %b}; paying in tonight's run")
    return PaymentPlan(when, gross_pence, 0,
                       f"due {due:%a %d %b}; paying on {when:%a %d %b}, the last pay day before it "
                       f"(the cash stays in the account until then)")
