"""The payment calendar: WHEN each bill is paid, under the owner's rules.

  * Pay on the last pay day on or before the due date: money stays in the account longest.
  * Exception: if the supplier offers an early-payment discount and the owner allows it,
    pay on the last pay day that still earns the discount.
  * A bill already due (or due before the next pay day) goes in today's run. On a weekend or a bank
    holiday there is no run, so it goes in the next business day's run.
  * The bank moves no money at weekends or on the owner's bank holidays: a date that lands on one
    moves to the business day before, so the bill is still paid on time.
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


def business_day_on_or_before(d: date, holidays) -> date:
    while d.weekday() >= 5 or d in holidays:
        d -= timedelta(days=1)
    return d


def business_day_on_or_after(d: date, holidays) -> date:
    while d.weekday() >= 5 or d in holidays:
        d += timedelta(days=1)
    return d


@dataclass
class PaymentPlan:
    pay_on: date
    amount_pence: int
    discount_pence: int
    why: str


def plan_payment(gross_pence: int, due: date, discount: tuple[int, date] | None, today: date,
                 rules: OwnerRules) -> PaymentPlan:
    holidays = set(rules.bank_holidays)

    def open_day(d: date) -> tuple[date, str]:
        moved = business_day_on_or_before(d, holidays)
        return moved, ("" if moved == d else f"; {d:%a %d %b} is a bank holiday")

    if discount and rules.take_early_discounts:
        bp, by = discount
        when, note = open_day(last_pay_day_on_or_before(by, rules.pay_day))
        if when >= today:
            saved = (gross_pence * bp + 5_000) // 10_000
            return PaymentPlan(when, gross_pence - saved, saved,
                               f"paying on {when:%a %d %b} to take the {bp / 100:g}% early-payment discount "
                               f"(saves {fmt(saved)}; offer ends {by:%d %b}{note})")
    when = last_pay_day_on_or_before(due, rules.pay_day) if rules.pay_on_due_date else next_pay_day_on_or_after(
        today, rules.pay_day)
    when, note = open_day(when)
    if when <= today:
        run = business_day_on_or_after(today, holidays)
        if run == today:
            return PaymentPlan(today, gross_pence, 0, f"due {due:%a %d %b}; paying in today's run")
        # An overdue bill that arrived on a Saturday used to be planned for that Saturday: a day with no pay
        # run, so the money left on the Monday while the daily cap had counted it against the Saturday.
        return PaymentPlan(run, gross_pence, 0,
                           f"due {due:%a %d %b}; the bank moves no money on {today:%a %d %b}, so paying in the "
                           f"next run, {run:%a %d %b}")
    if note:
        return PaymentPlan(when, gross_pence, 0,
                           f"due {due:%a %d %b}; paying on {when:%a %d %b}, the business day before the pay day"
                           f"{note} (the cash stays in the account until then)")
    return PaymentPlan(when, gross_pence, 0,
                       f"due {due:%a %d %b}; paying on {when:%a %d %b}, the last pay day before it "
                       f"(the cash stays in the account until then)")
