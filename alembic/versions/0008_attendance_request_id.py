"""A request id on guest and alumni meals, so a retry is not a second meal.

A member's own check-in is already protected by the one-meal-per-period index.
Guest and alumni rows have no such natural key (two guests in one meal is
ordinary), so the kiosk names each submission and the database refuses to
record the same one twice.

Revision ID: 0008
Revises: 0007
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

COLUMN = "request_id"
INDEX = "uq_attendance_request_id"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("attendance")}


def _indexes() -> set[str]:
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("attendance")}


def upgrade() -> None:
    # Adds only if missing, as every revision after 0001 does: that revision
    # builds the schema from models.py.
    if COLUMN not in _columns():
        op.add_column("attendance", sa.Column(COLUMN, sa.String(64), nullable=True))
    if INDEX not in _indexes():
        op.create_index(INDEX, "attendance", [COLUMN], unique=True)


def downgrade() -> None:
    if INDEX in _indexes():
        op.drop_index(INDEX, table_name="attendance")
    if COLUMN in _columns():
        op.drop_column("attendance", COLUMN)
