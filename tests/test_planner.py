"""The payment calendar. Found by a review on 30 Nov: a bill due on Sun 27 Dec was planned for the last
Friday before it, Fri 25 Dec, Christmas Day. No bank moves money that day, so the bill would have gone
out on 29 Dec, two days late."""

from __future__ import annotations

from datetime import date

from countersign.planner import plan_payment
from countersign.world.seed import build_world

RULES = build_world().rules
TODAY = date(2026, 12, 4)  # a Friday, the demo's business date


def test_a_pay_day_on_a_bank_holiday_moves_to_the_business_day_before():
    plan = plan_payment(620_000, date(2026, 12, 27), None, TODAY, RULES)
    assert plan.pay_on == date(2026, 12, 24)  # Thu 24 Dec, not Fri 25 Dec
    assert "Fri 25 Dec is a bank holiday" in plan.why


def test_an_ordinary_pay_day_is_unchanged():
    plan = plan_payment(130_638, date(2026, 12, 18), None, TODAY, RULES)
    assert plan.pay_on == date(2026, 12, 18) and "bank holiday" not in plan.why


def test_a_discount_deadline_on_a_bank_holiday_still_earns_the_discount():
    plan = plan_payment(54_000, date(2027, 1, 30), (200, date(2027, 1, 1)), TODAY, RULES)
    assert plan.pay_on == date(2026, 12, 31) and plan.discount_pence == 1_080  # Thu 31 Dec, before Fri 1 Jan
    assert "Fri 01 Jan is a bank holiday" in plan.why


def test_an_overdue_bill_that_arrives_on_a_weekend_goes_in_the_next_business_days_run():
    """Found while building the simulated month: a bill already due that arrived on a Saturday was planned
    for that Saturday, a day with no pay run (and its amount counted against the wrong day's cap)."""
    plan = plan_payment(32_000, date(2026, 12, 4), None, date(2026, 12, 5), RULES)  # due Fri, arrives Sat
    assert plan.pay_on == date(2026, 12, 7) and plan.discount_pence == 0  # Mon 7 Dec
    assert "next run, Mon 07 Dec" in plan.why


def test_an_overdue_bill_on_christmas_day_waits_for_the_first_business_day_after_it():
    plan = plan_payment(32_000, date(2026, 12, 20), None, date(2026, 12, 25), RULES)  # Fri 25 Dec, holiday
    assert plan.pay_on == date(2026, 12, 29)  # Sat, Sun, then Mon 28 Dec is a bank holiday too


def test_an_overdue_bill_on_a_business_day_still_goes_in_todays_run():
    plan = plan_payment(32_000, date(2026, 12, 1), None, TODAY, RULES)
    assert plan.pay_on == TODAY and plan.why.endswith("paying in today's run")


def test_a_rulebook_without_holidays_keeps_the_old_calendar():
    plain = RULES.model_copy(update={"bank_holidays": []})
    assert plan_payment(620_000, date(2026, 12, 27), None, TODAY, plain).pay_on == date(2026, 12, 25)
