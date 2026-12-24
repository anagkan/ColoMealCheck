"""A guest or alumni meal the kiosk had to send twice is still one meal."""
from __future__ import annotations

import pytest
import time_machine
from fastapi.testclient import TestClient

from app.db import get_db
from app.main import app
from app.models import Attendance, AuditLog
from app.services import scan as scan_service
from app.services.scan import record_guest, void_attendance
from tests.conftest import eastern

DINNER = eastern(2026, 1, 5, 18, 0)

GUEST = {"guest_first_name": "Sam", "guest_last_name": "Ortiz", "guest_netid": "sortiz"}
ALUM = {
    "first_name": "Casey", "last_name": "Whitman",
    "class_year": 2014, "email": "casey@example.com",
}


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    # A server error must come back as a 500, the way the kiosk would see it.
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def host(make_member):
    return make_member(first_name="Robin", last_name="Diallo")


@pytest.fixture(params=["guest", "alumni"])
def submit(request, client, host):
    """Post one kind of visitor meal, during a dinner that is always open."""
    path = f"/api/{request.param}"
    body = {**GUEST, "member_id": host.id} if request.param == "guest" else ALUM
    with time_machine.travel(DINNER, tick=False):
        yield lambda **extra: client.post(path, json={**body, **extra})


def test_a_retry_returns_the_same_meal(db, submit):
    first = submit(request_id="abc").json()
    second = submit(request_id="abc").json()
    assert second["attendance_id"] == first["attendance_id"]
    assert second["outcome"] == first["outcome"]
    assert db.query(Attendance).count() == 1


def test_a_retry_writes_no_second_audit_entry(db, submit):
    submit(request_id="abc")
    before = db.query(AuditLog).count()
    submit(request_id="abc")
    assert db.query(AuditLog).count() == before


def test_two_submissions_are_two_meals(db, submit):
    submit(request_id="abc")
    submit(request_id="def")
    assert db.query(Attendance).count() == 2


def test_a_kiosk_that_sends_no_id_still_works(db, submit):
    submit()
    submit()
    assert db.query(Attendance).count() == 2


def test_a_retry_that_races_the_first_attempt_is_caught_by_the_database(
    db, submit, monkeypatch
):
    first = submit(request_id="abc").json()
    real = scan_service._recorded_request
    # The lookup before the insert sees nothing yet; the one after it does.
    calls = {"n": 0}

    def lookup(*args):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(*args)

    monkeypatch.setattr(scan_service, "_recorded_request", lookup)
    assert submit(request_id="abc").json()["attendance_id"] == first["attendance_id"]
    assert db.query(Attendance).count() == 1


def test_a_retry_is_not_refused_by_the_quota_it_used_up(db, make_member):
    host = make_member()
    for request_id in ("one", "two"):
        record_guest(db, host, "Sam", "Ortiz", "sortiz", moment=DINNER, request_id=request_id)
    again = record_guest(db, host, "Sam", "Ortiz", "sortiz", moment=DINNER, request_id="two")
    assert again.ok and again.guests.used == 2


def test_a_retry_does_not_bring_back_an_undone_meal(db, make_member):
    host = make_member()
    row = record_guest(
        db, host, "Sam", "Ortiz", "sortiz", moment=DINNER, request_id="one"
    ).attendance
    void_attendance(db, row)
    record_guest(db, host, "Sam", "Ortiz", "sortiz", moment=DINNER, request_id="one")
    assert db.query(Attendance).filter(Attendance.voided_at.is_(None)).count() == 0


class TestBadInputIsRefusedNotCrashedOn:
    """A 500 looks like an outage to the kiosk, which then queues the meal."""

    def test_a_guest_name_too_long_for_its_column(self, client, host):
        response = client.post("/api/guest", json={
            **GUEST, "member_id": host.id,
            "guest_first_name": "x" * 80, "guest_last_name": "y" * 80,
        })
        assert response.status_code == 422
        assert "120 characters" in response.json()["detail"]

    def test_a_pin_with_an_accent_in_it(self, client, host):
        response = client.post("/api/guest", json={
            **GUEST, "member_id": host.id, "staff_pin": "é234", "override_reason": "x",
        })
        assert response.status_code == 403
