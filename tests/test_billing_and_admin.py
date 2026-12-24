"""Overage flags, the kiosk's clock, and what the admin forms will accept."""
from __future__ import annotations

import io
from datetime import date, datetime, timedelta, timezone

import pytest
import time_machine
from PIL import Image

from app.models import (
    Attendance,
    AttendanceKind,
    ClubSetting,
    CredentialType,
    MealPeriod,
    Member,
    PlanType,
)
from app.services import photos, reports
from app.services.club_settings import load_config
from app.services.scan import ScanOutcome, process_scan, void_attendance
from tests.conftest import eastern
from tests.test_api import admin_user, client, member, signed_in, wide_service  # noqa: F401

# Monday to Thursday of one meal week: breakfast, lunch and dinner each day.
WEEK = [
    eastern(2026, 1, 5 + day, hour, minute)
    for day in range(4)
    for hour, minute in ((9, 0), (12, 30), (18, 30))
]


def eat(db, member, moment):
    return process_scan(
        db, member.puid, CredentialType.MANUAL_PUID.value, moment=moment
    )


def overage_times(db, member):
    rows = (
        db.query(Attendance)
        .filter(
            Attendance.member_id == member.id,
            Attendance.is_overage.is_(True),
            Attendance.voided_at.is_(None),
        )
        .all()
    )
    return sorted(row.scanned_at.replace(tzinfo=None) for row in rows)


@pytest.fixture
def nine_plan(make_member):
    return make_member(first_name="Rae", last_name="Paa", plan_type=PlanType.RCA_PAA.value)


class TestOverageFlags:
    def test_undoing_a_meal_clears_the_overage_it_caused(self, db, nine_plan):
        meals = [eat(db, nine_plan, moment).attendance for moment in WEEK[:10]]
        assert meals[-1].is_overage

        void_attendance(db, meals[0])

        assert overage_times(db, nine_plan) == []
        billed = reports.monthly_overages(db, date(2026, 1, 1), date(2026, 1, 31))
        assert billed == []

    def test_a_meal_entered_late_moves_the_overage_to_the_last_meal(self, db, nine_plan):
        for moment in WEEK[3:12]:  # Tuesday to Thursday: nine meals, none over
            eat(db, nine_plan, moment)

        result = eat(db, nine_plan, WEEK[0])  # Monday breakfast, entered afterwards

        assert result.outcome == ScanOutcome.CHECKED_IN
        assert not result.attendance.is_overage
        assert overage_times(db, nine_plan) == [WEEK[11].replace(tzinfo=None)]

    def test_a_week_with_nothing_changed_keeps_its_flags(self, db, nine_plan):
        results = [eat(db, nine_plan, moment) for moment in WEEK[:11]]
        assert [r.outcome for r in results[9:]] == [ScanOutcome.CHECKED_IN_OVERAGE] * 2
        assert len(overage_times(db, nine_plan)) == 2

    def test_a_free_meal_never_counts(self, db, nine_plan):
        for moment in WEEK[:9]:
            eat(db, nine_plan, moment)
        lunch = db.query(MealPeriod).filter_by(weekday=3, name="Lunch").one()
        lunch.counts_toward_allotment = False
        db.commit()

        assert eat(db, nine_plan, WEEK[10]).outcome == ScanOutcome.CHECKED_IN
        void_attendance(db, eat(db, nine_plan, WEEK[11]).attendance)
        assert overage_times(db, nine_plan) == []


# A Tuesday afternoon, held still so times can be compared exactly.
NOW = datetime(2026, 1, 6, 19, 0, tzinfo=timezone.utc)


@pytest.fixture
def frozen():
    with time_machine.travel(NOW, tick=False):
        yield


def scanned_at(db, body):
    row = db.get(Attendance, body["attendance_id"])
    return row.scanned_at.replace(tzinfo=timezone.utc) if row.scanned_at.tzinfo is None \
        else row.scanned_at.astimezone(timezone.utc)


class TestTheKioskClock:
    """The kiosk sends when a meal was eaten and when it sent it, both by its own
    clock. The gap between the two is trusted; the clock itself is not."""

    def post(self, client, occurred, sent):
        return client.post("/api/scan", json={
            "value": "04A1B2C3D4E5F601",
            "occurred_at": occurred.isoformat(), "sent_at": sent.isoformat(),
        }).json()

    def test_a_live_tap_on_a_slow_clock_is_filed_now(
        self, client, db, member, wide_service, frozen
    ):
        slow = NOW - timedelta(hours=20)
        body = self.post(client, slow, slow)
        assert scanned_at(db, body) == NOW
        assert body["service_date"] == "2026-01-06"
        assert not body["warnings"]

    def test_a_replay_on_a_slow_clock_keeps_how_long_it_waited(
        self, client, db, member, wide_service, frozen
    ):
        sent = NOW - timedelta(hours=20)
        body = self.post(client, sent - timedelta(minutes=30), sent)
        assert scanned_at(db, body) == NOW - timedelta(minutes=30)
        assert not body["warnings"]

    @pytest.mark.parametrize("waited", [timedelta(hours=25), timedelta(minutes=-5)])
    def test_an_impossible_wait_is_filed_now_and_said_so(
        self, client, db, member, wide_service, frozen, waited
    ):
        body = self.post(client, NOW - waited, NOW)
        assert scanned_at(db, body) == NOW
        assert any("not usable" in w for w in body["warnings"])

    def test_a_guest_meal_is_placed_the_same_way(
        self, client, db, member, wide_service, frozen
    ):
        sent = NOW + timedelta(hours=3)  # a fast clock this time
        body = client.post("/api/guest", json={
            "member_id": member.id, "guest_first_name": "Sam", "guest_last_name": "Ortiz",
            "guest_netid": "sortiz",
            "occurred_at": (sent - timedelta(minutes=10)).isoformat(),
            "sent_at": sent.isoformat(),
        }).json()
        assert scanned_at(db, body) == NOW - timedelta(minutes=10)


class TestTheScheduleEditor:
    def add(self, signed_in, **fields):
        form = {"name": "Lunch", "weekday": "0", "start_time": "12:00", "end_time": "14:00",
                "counts": "on", **fields}
        return signed_in.post("/admin/schedule", data=form, follow_redirects=False)

    def test_a_removed_window_can_be_added_back(self, signed_in, db):
        lunch = db.query(MealPeriod).filter_by(weekday=0, name="Lunch").one()
        signed_in.post(f"/admin/schedule/{lunch.id}/delete")

        assert self.add(signed_in, start_time="12:15").status_code == 303

        db.refresh(lunch)
        assert lunch.is_active and lunch.start_time.isoformat() == "12:15:00"
        assert db.query(MealPeriod).filter_by(weekday=0, name="Lunch").count() == 1

    def test_an_unticked_box_adds_a_free_window(self, signed_in, db):
        form = {"name": "Study Break", "weekday": "2", "start_time": "21:00",
                "end_time": "22:00"}
        signed_in.post("/admin/schedule", data=form)
        added = db.query(MealPeriod).filter_by(name="Study Break").one()
        assert added.counts_toward_allotment is False

    @pytest.mark.parametrize("fields, said", [
        ({}, "already has a window called Lunch"),
        ({"name": " "}, "Give the window a name"),
        ({"name": "Late", "end_time": "12:00"}, "same time"),
        ({"name": "Late", "weekday": "9"}, "Choose a day"),
        ({"name": "Late", "start_time": "noon"}, "opening and a closing time"),
    ])
    def test_a_bad_window_is_refused_with_a_reason(self, signed_in, db, fields, said):
        before = db.query(MealPeriod).count()
        response = self.add(signed_in, **fields)
        assert response.status_code == 422
        assert said in response.text
        assert db.query(MealPeriod).count() == before


class TestTheMemberForms:
    FORM = {"first_name": "Noel", "last_name": "Ward", "puid": "905559876",
            "plan_type": PlanType.PLAN_19.value, "status_value": "active"}

    @pytest.mark.parametrize("fields", [
        {"puid": "12"}, {"plan_type": "gold"}, {"status_value": "royalty"},
        {"class_year": "next year"}, {"first_name": " "},
    ])
    def test_bad_values_are_refused_on_add(self, signed_in, db, fields):
        response = signed_in.post("/admin/members", data={**self.FORM, **fields})
        assert response.status_code == 422
        assert db.query(Member).count() == 0

    def test_a_puid_another_member_holds_is_refused_on_edit(self, signed_in, db, member):
        signed_in.post("/admin/members", data=self.FORM)
        noel = db.query(Member).filter_by(first_name="Noel").one()

        response = signed_in.post(
            f"/admin/members/{noel.id}", data={**self.FORM, "puid": member.puid}
        )

        assert response.status_code == 409
        db.refresh(noel)
        assert noel.puid == "905559876"

    def test_a_member_with_an_old_style_puid_can_still_be_edited(self, signed_in, db):
        old = Member(first_name="Old", last_name="Card", puid="P-17")
        db.add(old)
        db.commit()
        response = signed_in.post(f"/admin/members/{old.id}", data={
            **self.FORM, "first_name": "Old", "last_name": "Card", "puid": "P-17",
            "plan_type": PlanType.PLAN_14.value,
        }, follow_redirects=False)
        assert response.status_code == 303
        db.refresh(old)
        assert old.plan_type == PlanType.PLAN_14.value


class TestTheSettingsPage:
    @pytest.mark.parametrize("key, value", [
        ("week_start_day", "banana"), ("week_start_day", "7"),
        ("plan_14_meals", "-3"), ("result_screen_seconds", "0"), ("nonsense", "1"),
    ])
    def test_a_bad_value_saves_nothing(self, signed_in, db, key, value):
        response = signed_in.post(
            "/admin/settings", data={"plan_19_meals": "18", key: value}
        )
        assert response.status_code == 422
        assert key in response.text
        assert load_config(db).plan_19_meals == 19
        assert db.get(ClubSetting, "nonsense") is None

    def test_good_values_are_saved(self, signed_in, db):
        response = signed_in.post(
            "/admin/settings", data={"plan_19_meals": "18", "week_start_day": "6"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        db.expire_all()
        assert (load_config(db).plan_19_meals, load_config(db).week_start_day) == (18, 6)


class TestPhotos:
    def test_a_sideways_phone_photo_is_saved_upright(self, member):
        image = Image.new("RGB", (400, 200), "red")
        exif = image.getexif()
        exif[0x0112] = 6  # "turn 90 degrees clockwise to display"
        raw = io.BytesIO()
        image.save(raw, "JPEG", exif=exif)

        name = photos.save_image_bytes(raw.getvalue(), member.id)

        assert Image.open(photos.photo_dir() / name).size == (200, 400)

    def test_an_enormous_image_is_refused_not_crashed_on(self, member):
        raw = io.BytesIO()
        Image.new("1", (20000, 20000)).save(raw, "PNG")
        with pytest.raises(photos.PhotoError, match="too large"):
            photos.save_image_bytes(raw.getvalue(), member.id)
