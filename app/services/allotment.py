"""Weekly meal-plan usage.

Guest meals live in their own bucket and never move these numbers — a member
who hosts three guests in a week still has their full 19, 14 or 9 for themselves.

Most plans are one number per week. The sophomore plan is two: so many
breakfasts, plus so many of everything else (lunch, dinner, brunch). The two
never borrow from each other, so whether a meal is an overage depends on which
bucket its period draws from — see WeeklyUsage.is_over_for.

A period is a breakfast if it is *named* Breakfast. The schedule editor already
names every window, and a column that had to be kept in step with the name would
just be a second way to get it wrong.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import Attendance, AttendanceKind, MealPeriod, Member
from app.services.club_settings import ClubConfig
from app.services.periods import week_bounds

BREAKFAST = "breakfast"


def is_breakfast(period: MealPeriod | None) -> bool:
    return period is not None and period.name.strip().lower() == BREAKFAST


# The same test, as SQL, for the counting queries. A row with no period attached
# is not a breakfast — it lands in the other bucket.
IS_BREAKFAST_SQL = func.lower(func.trim(MealPeriod.name)) == BREAKFAST

# Rows that spend an allotment at all. A period flagged as not counting (a
# club-wide free feed, say) is recorded but does not spend the allotment. Rows
# with no period attached still count.
COUNTS_TOWARD_ALLOTMENT_SQL = (MealPeriod.counts_toward_allotment.is_(True)) | (
    Attendance.meal_period_id.is_(None)
)


@dataclass(frozen=True)
class Bucket:
    label: str  # plural noun, as printed: "breakfasts", "other meals"
    used: int
    allotment: int

    @property
    def remaining(self) -> int:
        return max(0, self.allotment - self.used)

    @property
    def over_by(self) -> int:
        return max(0, self.used - self.allotment)

    @property
    def is_over(self) -> bool:
        return self.used >= self.allotment

    @property
    def summary(self) -> str:
        return f"{self.used} of {self.allotment} {self.label}"


@dataclass(frozen=True)
class WeeklyUsage:
    week_start: date
    week_end: date
    used: int
    allotment: int | None
    # Set only on a split plan, and then always both.
    breakfasts: Bucket | None = None
    other_meals: Bucket | None = None

    @property
    def has_plan(self) -> bool:
        return self.allotment is not None

    @property
    def is_split(self) -> bool:
        return self.breakfasts is not None

    @property
    def buckets(self) -> tuple[Bucket, ...]:
        if self.breakfasts is None or self.other_meals is None:
            return ()
        return (self.breakfasts, self.other_meals)

    @property
    def remaining(self) -> int | None:
        if self.allotment is None:
            return None
        if self.is_split:
            return sum(b.remaining for b in self.buckets)
        return max(0, self.allotment - self.used)

    @property
    def over_by(self) -> int:
        """Meals eaten past the plan this week.

        Summed per bucket on a split plan: six breakfasts and no lunches is one
        over, even though six is less than the plan's total of ten.
        """
        if self.allotment is None:
            return 0
        if self.is_split:
            return sum(b.over_by for b in self.buckets)
        return max(0, self.used - self.allotment)

    @property
    def is_over(self) -> bool:
        """True once the member has already spent their whole allotment.

        Evaluated *before* the meal being scanned is written, so this answers
        "would this next meal be an overage?". On a split plan that depends on
        the meal, so ask is_over_for(period) instead; this answers "is every
        bucket spent?".
        """
        if self.allotment is None:
            return False
        if self.is_split:
            return all(b.is_over for b in self.buckets)
        return self.used >= self.allotment

    def bucket_for(self, period: MealPeriod | None) -> Bucket | None:
        if not self.is_split:
            return None
        return self.breakfasts if is_breakfast(period) else self.other_meals

    def is_over_for(self, period: MealPeriod | None) -> bool:
        """Would a meal in `period` be an overage?"""
        bucket = self.bucket_for(period)
        if bucket is not None:
            return bucket.is_over
        return self.is_over

    def summary_for(self, period: MealPeriod | None) -> str:
        """The one count that matters for a meal in `period`, for a message."""
        bucket = self.bucket_for(period)
        if bucket is not None:
            return bucket.summary
        return f"{self.used} of {self.allotment}"

    @property
    def summary(self) -> str | None:
        """Every count on the plan, for a status line. None with no plan."""
        if self.allotment is None:
            return None
        if self.is_split:
            return ", ".join(b.summary for b in self.buckets) + " this week"
        return f"{self.used} of {self.allotment} this week"


def usage_from_counts(
    start: date,
    end: date,
    plan_type: str,
    config: ClubConfig,
    used: int,
    breakfasts: int,
) -> WeeklyUsage:
    """Assemble usage from counts already taken.

    `used` is every counted meal in the week; `breakfasts` is the share of
    those eaten at breakfast. Shared by the kiosk path and the weekly report, so
    the bucket arithmetic lives in exactly one place.
    """
    allotment = config.allotment_for(plan_type)
    breakfast_allotment = config.breakfast_allotment_for(plan_type)
    if allotment is None or breakfast_allotment is None:
        return WeeklyUsage(week_start=start, week_end=end, used=used, allotment=allotment)
    return WeeklyUsage(
        week_start=start,
        week_end=end,
        used=used,
        allotment=allotment,
        breakfasts=Bucket("breakfasts", breakfasts, breakfast_allotment),
        other_meals=Bucket("other meals", used - breakfasts, allotment - breakfast_allotment),
    )


def count_member_meals(db: Session, member_id: int, start: date, end: date) -> int:
    return count_member_meals_split(db, member_id, start, end)[0]


def count_member_meals_split(
    db: Session, member_id: int, start: date, end: date
) -> tuple[int, int]:
    """(counted meals, of which breakfasts) for one member over [start, end]."""
    stmt = (
        select(
            func.count(Attendance.id),
            func.sum(case((IS_BREAKFAST_SQL, 1), else_=0)),
        )
        .join(MealPeriod, Attendance.meal_period_id == MealPeriod.id, isouter=True)
        .where(
            Attendance.member_id == member_id,
            Attendance.kind == AttendanceKind.MEMBER.value,
            Attendance.voided_at.is_(None),
            Attendance.service_date >= start,
            Attendance.service_date <= end,
            COUNTS_TOWARD_ALLOTMENT_SQL,
        )
    )
    used, breakfasts = db.execute(stmt).one()
    return int(used or 0), int(breakfasts or 0)


def refresh_overages(
    db: Session, member: Member, service_date: date, config: ClubConfig
) -> int:
    """Re-mark which of a member's meals that week are overages.

    `is_overage` is decided when a meal is written, from the meals already on
    file. A meal undone or entered late changes that count for every meal after
    it, and the monthly overage list bills from the flag. So whenever a week
    changes other than at its end, its flags are worked out again here, in the
    order the meals were eaten.

    Returns how many flags changed.
    """
    start, end = week_bounds(service_date, config.week_start_day)
    allotment = config.allotment_for(member.plan_type)
    breakfast_allotment = config.breakfast_allotment_for(member.plan_type)
    rows = db.execute(
        select(Attendance, MealPeriod)
        .join(MealPeriod, Attendance.meal_period_id == MealPeriod.id, isouter=True)
        .where(
            Attendance.member_id == member.id,
            Attendance.kind == AttendanceKind.MEMBER.value,
            Attendance.voided_at.is_(None),
            Attendance.service_date >= start,
            Attendance.service_date <= end,
        )
        .order_by(Attendance.service_date, Attendance.scanned_at, Attendance.id)
    ).all()

    changed = 0
    eaten: dict[str, int] = {}
    for row, period in rows:
        over = False
        if allotment is not None and (period is None or period.counts_toward_allotment):
            # The same buckets WeeklyUsage.is_over_for judges a new meal by.
            if breakfast_allotment is None:
                bucket, limit = "all", allotment
            elif is_breakfast(period):
                bucket, limit = "breakfasts", breakfast_allotment
            else:
                bucket, limit = "other", allotment - breakfast_allotment
            over = eaten.get(bucket, 0) >= limit
            eaten[bucket] = eaten.get(bucket, 0) + 1
        if row.is_overage != over:
            row.is_overage = over
            changed += 1
    db.commit()
    return changed


def apply_plan_change(
    db: Session, members: Iterable[Member], today: date, config: ClubConfig
) -> int:
    """Re-mark overages after a plan or allotment changes.

    A change applies to the whole meal week it is made in, so a member moved
    from 14 to 19 meals on Thursday is not billed for Monday's 15th meal. Earlier
    weeks keep their flags: those months may already have been billed under the
    plan the member had then.

    Returns how many flags changed.
    """
    return sum(refresh_overages(db, member, today, config) for member in members)


def members_eating_in_week(
    db: Session, day: date, config: ClubConfig
) -> list[Member]:
    """Members with a meal of their own in the meal week containing `day`."""
    start, end = week_bounds(day, config.week_start_day)
    eaten = select(Attendance.member_id).where(
        Attendance.kind == AttendanceKind.MEMBER.value,
        Attendance.voided_at.is_(None),
        Attendance.service_date >= start,
        Attendance.service_date <= end,
    )
    return list(db.scalars(select(Member).where(Member.id.in_(eaten))))


def weekly_usage(
    db: Session, member: Member, service_date: date, config: ClubConfig
) -> WeeklyUsage:
    start, end = week_bounds(service_date, config.week_start_day)
    used, breakfasts = count_member_meals_split(db, member.id, start, end)
    return usage_from_counts(start, end, member.plan_type, config, used, breakfasts)
