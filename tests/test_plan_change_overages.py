"""A plan change re-marks the current week's overages, and only that week's."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
import time_machine
from sqlalchemy import select

from app.models import Attendance, AuditLog, CredentialType, PlanType
from app.services import reports
from app.services.scan import process_scan
from tests.conftest import eastern, wall_clock
from tests.test_api import admin_user, client, signed_in  # noqa: F401

# Monday to Thursday of the week of 5 January 2026: breakfast, lunch, dinner.
THIS_WEEK = [
    eastern(2026, 1, 5 + day, hour, minute)
    for day in range(4)
    for hour, minute in ((9, 0), (12, 30), (18, 30))
]
# The same twelve meals one week earlier.
LAST_WEEK = [
    eastern(2025, 12, 29 + day, hour, minute)
    for day in range(3)
    for hour, minute in ((9, 0), (12, 30), (18, 30))
] + [eastern(2026, 1, 1, hour, minute) for hour, minute in ((9, 0), (12, 30), (18, 30))]

# Friday morning of that week, when the change is made.
FRIDAY = datetime(2026, 1, 9, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def friday():
    with time_machine.travel(FRIDAY, tick=False):
        yield


def eat(db, member, moments):
    for moment in moments:
        process_scan(db, member.puid, CredentialType.MANUAL_PUID.value, moment=moment)


def overages(db, member, start=date(2026, 1, 5)):
    rows = db.scalars(
        select(Attendance).where(
            Attendance.member_id == member.id,
            Attendance.is_overage.is_(True),
            Attendance.voided_at.is_(None),
            Attendance.service_date >= start,
        )
    )
    return sorted(wall_clock(row.scanned_at) for row in rows)


def edit_plan(signed_in, member, plan_type):
    response = signed_in.post(f"/admin/members/{member.id}", data={
        "first_name": member.first_name, "last_name": member.last_name,
        "puid": member.puid, "plan_type": plan_type, "status_value": member.status,
    }, follow_redirects=False)
    assert response.status_code == 303


def last_audit(db, action):
    return db.scalar(
        select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id.desc())
    )


@pytest.fixture
def nine_plan(make_member):
    return make_member(first_name="Rae", last_name="Paa", plan_type=PlanType.RCA_PAA.value)


class TestEditingAMember:
    def test_an_upgrade_clears_this_weeks_overages(self, signed_in, db, nine_plan):
        eat(db, nine_plan, THIS_WEEK)
        assert len(overages(db, nine_plan)) == 3

        edit_plan(signed_in, nine_plan, PlanType.PLAN_19.value)

        db.expire_all()
        assert overages(db, nine_plan) == []
        assert reports.monthly_overages(db, date(2026, 1, 1), date(2026, 1, 31)) == []
        entry = last_audit(db, "member.entitlement_changed")
        assert entry.detail["overage_flags_changed"] == 3

    def test_a_downgrade_flags_the_meals_past_the_new_plan(self, signed_in, db, make_member):
        member = make_member(plan_type=PlanType.PLAN_19.value)
        eat(db, member, THIS_WEEK)
        assert overages(db, member) == []

        edit_plan(signed_in, member, PlanType.RCA_PAA.value)

        db.expire_all()
        assert overages(db, member) == [wall_clock(m) for m in THIS_WEEK[9:]]

    def test_earlier_weeks_keep_the_flags_they_were_billed_on(self, signed_in, db, nine_plan):
        eat(db, nine_plan, LAST_WEEK + THIS_WEEK)

        edit_plan(signed_in, nine_plan, PlanType.PLAN_19.value)

        db.expire_all()
        assert overages(db, nine_plan, start=date(2025, 12, 29)) == [
            wall_clock(m) for m in LAST_WEEK[9:]
        ]

    def test_an_edit_that_keeps_the_plan_changes_no_flags(self, signed_in, db, nine_plan):
        eat(db, nine_plan, THIS_WEEK)
        signed_in.post(f"/admin/members/{nine_plan.id}", data={
            "first_name": "Rae", "last_name": "Paa", "puid": nine_plan.puid,
            "plan_type": PlanType.RCA_PAA.value, "status_value": "leave",
        })
        db.expire_all()
        assert len(overages(db, nine_plan)) == 3
        assert "overage_flags_changed" not in last_audit(db, "member.entitlement_changed").detail


class TestTheSettingsPage:
    def test_a_bigger_allotment_clears_this_weeks_overages(self, signed_in, db, nine_plan):
        eat(db, nine_plan, THIS_WEEK)

        signed_in.post("/admin/settings", data={"plan_rca_paa_meals": "12"})

        db.expire_all()
        assert overages(db, nine_plan) == []
        assert last_audit(db, "settings.updated").detail["overage_flags_changed"] == 3

    def test_a_new_week_start_re_marks_the_week_it_now_makes(self, signed_in, db, nine_plan):
        eat(db, nine_plan, THIS_WEEK)  # Thursday's three meals are the 10th to 12th

        # Weeks now start on Wednesday, so this one holds only Wednesday and Thursday.
        signed_in.post("/admin/settings", data={"week_start_day": "2"})

        db.expire_all()
        assert overages(db, nine_plan) == []

    def test_an_unrelated_setting_changes_no_flags(self, signed_in, db, nine_plan):
        eat(db, nine_plan, THIS_WEEK)
        signed_in.post("/admin/settings", data={"undo_window_seconds": "90"})
        db.expire_all()
        assert len(overages(db, nine_plan)) == 3
        assert "overage_flags_changed" not in last_audit(db, "settings.updated").detail


class TestTheRosterImport:
    def test_a_plan_changed_by_import_re_marks_the_week(self, signed_in, db, nine_plan):
        eat(db, nine_plan, THIS_WEEK)
        text = f"first_name,last_name,puid,plan_type\nRae,Paa,{nine_plan.puid},plan_19\n"

        response = signed_in.post(
            "/admin/members/import",
            data={"csv_text": text, "filename": "roster.csv", "confirm": "1"},
        )

        assert response.status_code == 200
        db.expire_all()
        assert overages(db, nine_plan) == []
        entry = last_audit(db, "roster.imported")
        assert entry.detail["plan_changed"] == [nine_plan.id]
        assert entry.detail["overage_flags_changed"] == 3
