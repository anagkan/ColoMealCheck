"""CSV exports must not hand a spreadsheet a formula to run."""
from __future__ import annotations

import csv
import io
from datetime import date

import pytest

from app.services.reports import to_csv
from tests.test_api import admin_user, client, member, signed_in, wide_service  # noqa: F401


def cells(body: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(body)))[1:]


class TestToCsv:
    @pytest.mark.parametrize(
        "value",
        ["=1+1", "+1+1", "-1+1", "@SUM(A1)", "\t=1", "\r=1", "  =HYPERLINK(\"x\")"],
    )
    def test_formula_text_is_quoted(self, value):
        assert cells(to_csv(["a"], [[value]])) == [["'" + value]]

    @pytest.mark.parametrize("value", ["Avery", "O'Brien", "a=b", "2026-01-05T18:30:00", ""])
    def test_ordinary_text_is_left_alone(self, value):
        assert cells(to_csv(["a"], [[value]])) == [[value]]

    def test_numbers_and_dates_are_left_alone(self):
        assert cells(to_csv(["a", "b", "c"], [[-3, 19, date(2026, 1, 5)]])) == [
            ["-3", "19", "2026-01-05"]
        ]


def test_a_guest_name_typed_at_the_kiosk_exports_as_text(signed_in, member, wide_service):
    response = signed_in.post(
        "/api/guest",
        json={
            "member_id": member.id,
            "guest_first_name": "=HYPERLINK(\"http://example.invalid\")",
            "guest_last_name": "Smith",
            "guest_netid": "",
            "guest_netid_reason": "@visiting parent",
        },
    )
    assert response.json()["outcome"] == "guest_recorded"

    (row,) = csv.DictReader(io.StringIO(signed_in.get("/admin/reports/daily.csv").text))
    assert row["guest_name"] == "'=HYPERLINK(\"http://example.invalid\") Smith"
    assert row["guest_netid_reason"] == "'@visiting parent"
    assert row["member"] == "Avery Chen"
