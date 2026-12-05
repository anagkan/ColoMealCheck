"""The sophomore plan: two weekly buckets that never borrow from each other.

So many weekday breakfasts, plus so many of everything else (lunch, dinner,
brunch). Overages are judged per bucket, and — as on every plan — never block.
And no guest meals: hosting one takes a staff override.
"""
from __future__ import annotations

from datetime import date, time

import pytest

from app.models import Attendance, AttendanceKind, MealPeriod, PlanType
from app.services import credentials as credential_service
from app.services.club_settings import set_value
from app.services.reports import weekly_usage_report
from app.services.scan import ScanOutcome, process_scan, record_guest
from tests.conftest import eastern

MONDAY = date(2026, 1, 5)
CARD = "SOPH0001"

# (day of January 2026, hour) for five non-breakfast meals in the week of Jan 5.
FIVE_OTHER_MEALS = [(5, 12), (5, 18), (6, 12), (6, 18), (7, 12)]


@pytest.fixture
def sophomore(db, make_member):
    member = make_member(first_name="Sam", last_name="Ortiz", plan_type=PlanType.SOPHOMORE.value)
    credential_service.bind_card(db, member, CARD)
    db.commit()
    return member


def scan(db, day: int, hour: int, minute: int = 0, **kwargs):
    return process_scan(db, CARD, moment=eastern(2026, 1, day, hour, minute), **kwargs)


def test_breakfast_draws_from_the_breakfast_bucket(db, sophomore):
    result = scan(db, 5, 8, 30)

    assert result.outcome is ScanOutcome.CHECKED_IN
    assert result.weekly.breakfasts.used == 1
    assert result.weekly.other_meals.used == 0
    assert result.message == "Checked in — 1 of 5 breakfasts this week."
    assert result.weekly.summary == "1 of 5 breakfasts, 0 of 5 other meals this week"


def test_lunch_dinner_and_brunch_draw_from_the_other_bucket(db, sophomore):
    scan(db, 5, 12)
    scan(db, 5, 18)
    result = scan(db, 10, 12)  # Saturday brunch

    assert result.outcome is ScanOutcome.CHECKED_IN
    assert result.weekly.breakfasts.used == 0
    assert result.weekly.other_meals.used == 3
    assert result.message == "Checked in — 3 of 5 other meals this week."


def test_every_weekday_breakfast_is_within_plan(db, sophomore):
    for day in range(5, 10):
        result = scan(db, day, 8, 30)
        assert result.outcome is ScanOutcome.CHECKED_IN
    assert result.weekly.breakfasts.used == 5
    assert result.attendance.is_overage is False


def test_sixth_other_meal_is_an_overage_even_with_breakfasts_unused(db, sophomore):
    for day, hour in FIVE_OTHER_MEALS:
        assert scan(db, day, hour).outcome is ScanOutcome.CHECKED_IN

    result = scan(db, 7, 18)

    assert result.outcome is ScanOutcome.CHECKED_IN_OVERAGE
    assert result.attendance.is_overage is True
    assert result.message == "Over plan — 6 of 5 other meals this week."
    # Six meals is under the plan's total of ten; it is still one over.
    assert result.weekly.used == 6
    assert result.weekly.over_by == 1


def test_breakfast_is_still_within_plan_once_other_meals_are_spent(db, sophomore):
    for day, hour in FIVE_OTHER_MEALS:
        scan(db, day, hour)

    result = scan(db, 8, 8, 30)

    assert result.outcome is ScanOutcome.CHECKED_IN
    assert result.attendance.is_overage is False


def test_extra_breakfast_is_an_overage_even_with_other_meals_unused(db, sophomore):
    """The default schedule has only five breakfasts, so the realistic way to
    eat a sixth is a weekend breakfast staff have added."""
    db.add(
        MealPeriod(
            name="Breakfast", weekday=5, start_time=time(8, 0), end_time=time(10, 0),
            counts_toward_allotment=True, is_active=True, sort_order=5,
        )
    )
    db.commit()
    for day in range(5, 10):
        scan(db, day, 8, 30)

    result = scan(db, 10, 8, 30)

    assert result.outcome is ScanOutcome.CHECKED_IN_OVERAGE
    assert result.message == "Over plan — 6 of 5 breakfasts this week."
    assert result.weekly.other_meals.used == 0


def test_buckets_reset_the_following_monday(db, sophomore):
    for day, hour in FIVE_OTHER_MEALS:
        scan(db, day, hour)

    result = scan(db, 12, 12)

    assert result.outcome is ScanOutcome.CHECKED_IN
    assert result.weekly.other_meals.used == 1


def test_bucket_sizes_come_from_settings(db, sophomore):
    set_value(db, "plan_sophomore_breakfasts", "3")
    set_value(db, "plan_sophomore_other_meals", "7")

    result = scan(db, 5, 12)

    assert result.weekly.allotment == 10
    assert result.weekly.breakfasts.allotment == 3
    assert result.message == "Checked in — 1 of 7 other meals this week."


def test_weekly_report_judges_overage_per_bucket(db, sophomore, config):
    for day, hour in FIVE_OTHER_MEALS + [(7, 18)]:
        scan(db, day, hour)
    scan(db, 8, 8, 30)

    (row,) = [r for r in weekly_usage_report(db, MONDAY, config) if r.member.id == sophomore.id]

    assert row.used == 7
    assert row.allotment == 10
    assert row.usage.breakfasts.used == 1
    assert row.over_by == 1
    assert row.remaining == 4  # four breakfasts; no other meals left
    assert row.overages == 1


GUEST = ("Jess", "Nakamura", "jnakamura")


def test_a_sophomore_cannot_host_a_guest_without_an_override(db, sophomore):
    result = record_guest(db, sophomore, *GUEST, moment=eastern(2026, 1, 5, 18, 0))

    assert result.outcome is ScanOutcome.GUEST_QUOTA_EXCEEDED
    assert result.guests.quota == 0
    assert result.message == (
        "Sam's meal plan does not include guest meals. Staff override required."
    )
    assert db.query(Attendance).filter_by(kind=AttendanceKind.GUEST.value).count() == 0


def test_staff_can_still_override_for_a_sophomore(db, sophomore):
    result = record_guest(
        db, sophomore, *GUEST, moment=eastern(2026, 1, 5, 18, 0),
        override_by="jo", override_reason="prospective member",
    )

    assert result.outcome is ScanOutcome.GUEST_RECORDED
    assert result.attendance.override_by == "jo"


@pytest.mark.parametrize("category", ["guest_is_family", "guest_is_professor"])
def test_family_and_professor_guests_need_no_override(db, sophomore, category):
    """These never spend a guest meal on any plan, so a plan with none is no bar."""
    result = record_guest(
        db, sophomore, "Pat", "Ortiz", moment=eastern(2026, 1, 5, 18, 0), **{category: True}
    )

    assert result.outcome is ScanOutcome.GUEST_RECORDED


def test_sophomore_guest_meals_come_from_their_own_setting(db, sophomore):
    set_value(db, "plan_sophomore_guest_meals", "1")

    result = record_guest(db, sophomore, *GUEST, moment=eastern(2026, 1, 5, 18, 0))

    assert result.outcome is ScanOutcome.GUEST_RECORDED
    assert result.guests.quota == 1


def test_other_plans_keep_the_club_wide_guest_quota(db, make_member, config):
    member = make_member(plan_type=PlanType.PLAN_14.value)

    result = record_guest(db, member, *GUEST, moment=eastern(2026, 1, 5, 18, 0))

    assert result.outcome is ScanOutcome.GUEST_RECORDED
    assert result.guests.quota == config.guest_meals_per_month
