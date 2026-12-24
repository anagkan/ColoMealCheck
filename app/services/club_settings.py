"""Operational knobs, stored in the database so staff can change them.

Every number the rules engine cares about is read through here — there are no
magic 19s, 14s, 9s or 2s in the service code.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.models import ClubSetting, PlanType

DEFAULTS: dict[str, tuple[str, str]] = {
    "week_start_day": ("0", "First day of the meal week. 0=Monday .. 6=Sunday."),
    "guest_meals_per_month": ("2", "Guest meals each member may host per calendar month."),
    "plan_19_meals": ("19", "Weekly meal allotment for the 19-meal plan."),
    "plan_14_meals": ("14", "Weekly meal allotment for the 14-meal plan."),
    "plan_rca_paa_meals": ("9", "Weekly meal allotment for the RCA/PAA plan."),
    "plan_sophomore_breakfasts": ("5", "Weekly breakfasts on the sophomore plan."),
    "plan_sophomore_other_meals": (
        "5",
        "Weekly lunches, dinners and brunches on the sophomore plan.",
    ),
    "plan_sophomore_guest_meals": (
        "0",
        "Guest meals a sophomore may host per calendar month.",
    ),
    "result_screen_seconds": ("6", "How long the kiosk shows a check-in result."),
    "undo_window_seconds": ("60", "How long after a check-in the kiosk offers Undo."),
}

# The values each setting may take. load_config falls back to the default for
# anything it cannot read, so without these a typo was saved, shown back on the
# Settings page, and quietly ignored.
LIMITS: dict[str, tuple[int, int]] = {
    "week_start_day": (0, 6),
    "guest_meals_per_month": (0, 31),
    "plan_19_meals": (0, 50),
    "plan_14_meals": (0, 50),
    "plan_rca_paa_meals": (0, 50),
    "plan_sophomore_breakfasts": (0, 50),
    "plan_sophomore_other_meals": (0, 50),
    "plan_sophomore_guest_meals": (0, 31),
    "result_screen_seconds": (1, 300),
    "undo_window_seconds": (0, 3600),
}


def check_setting(key: str, value: str) -> str | None:
    """Why `value` cannot be saved as `key`, or None if it can."""
    if key not in LIMITS:
        return f"{key} is not a setting."
    low, high = LIMITS[key]
    try:
        number = int(value)
    except ValueError:
        number = None
    if number is None or not low <= number <= high:
        return f"{key} must be a whole number from {low} to {high}."
    return None


@dataclass(frozen=True)
class ClubConfig:
    week_start_day: int
    guest_meals_per_month: int
    plan_19_meals: int
    plan_14_meals: int
    plan_rca_paa_meals: int
    plan_sophomore_breakfasts: int
    plan_sophomore_other_meals: int
    plan_sophomore_guest_meals: int
    result_screen_seconds: int
    undo_window_seconds: int

    def allotment_for(self, plan_type: str) -> int | None:
        """Weekly meal allowance, or None for members with no meal plan.

        For a split plan this is the total across both buckets — right for
        "how much of the plan did they eat", wrong for "is this meal an
        overage". The latter is decided per bucket; see breakfast_allotment_for.
        """
        if plan_type == PlanType.PLAN_19.value:
            return self.plan_19_meals
        if plan_type == PlanType.PLAN_14.value:
            return self.plan_14_meals
        if plan_type == PlanType.RCA_PAA.value:
            return self.plan_rca_paa_meals
        if plan_type == PlanType.SOPHOMORE.value:
            return self.plan_sophomore_breakfasts + self.plan_sophomore_other_meals
        return None

    def guest_quota_for(self, plan_type: str) -> int:
        """Guest meals a member on `plan_type` may host per calendar month."""
        if plan_type == PlanType.SOPHOMORE.value:
            return self.plan_sophomore_guest_meals
        return self.guest_meals_per_month

    def breakfast_allotment_for(self, plan_type: str) -> int | None:
        """Breakfasts held in their own bucket, or None on a single-bucket plan.

        On a split plan breakfasts and other meals never borrow from each
        other: a sixth breakfast is an overage even with lunches to spare.
        """
        if plan_type == PlanType.SOPHOMORE.value:
            return self.plan_sophomore_breakfasts
        return None


def load_config(db: Session) -> ClubConfig:
    stored = {row.key: row.value for row in db.query(ClubSetting).all()}

    def as_int(key: str) -> int:
        raw = stored.get(key, DEFAULTS[key][0])
        try:
            return int(raw)
        except (TypeError, ValueError):
            return int(DEFAULTS[key][0])

    return ClubConfig(
        week_start_day=as_int("week_start_day"),
        guest_meals_per_month=as_int("guest_meals_per_month"),
        plan_19_meals=as_int("plan_19_meals"),
        plan_14_meals=as_int("plan_14_meals"),
        plan_rca_paa_meals=as_int("plan_rca_paa_meals"),
        plan_sophomore_breakfasts=as_int("plan_sophomore_breakfasts"),
        plan_sophomore_other_meals=as_int("plan_sophomore_other_meals"),
        plan_sophomore_guest_meals=as_int("plan_sophomore_guest_meals"),
        result_screen_seconds=as_int("result_screen_seconds"),
        undo_window_seconds=as_int("undo_window_seconds"),
    )


def ensure_defaults(db: Session) -> None:
    existing = {row.key for row in db.query(ClubSetting).all()}
    for key, (value, description) in DEFAULTS.items():
        if key not in existing:
            db.add(ClubSetting(key=key, value=value, description=description))
    db.commit()


def set_value(db: Session, key: str, value: str) -> None:
    row = db.get(ClubSetting, key)
    if row is None:
        row = ClubSetting(key=key, value=value, description=DEFAULTS.get(key, ("", ""))[1])
        db.add(row)
    else:
        row.value = value
    db.commit()
